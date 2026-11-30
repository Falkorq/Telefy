"""``bot`` command line entry point.

Commands are thin wrappers around the shared services. Each command builds a
:class:`CliContext`, opens the SQLite database, runs one async action and closes
the resources again. The Telegram bot is created lazily, so preview and report
commands never need a Bot token connection.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import typer
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError
from PIL import ImageFont
from pydantic import ValidationError

from .audio.analyze import analyze_file
from .audio.providers import build_providers
from .audio.providers.base import AUDIO_EXTENSIONS, AudioProvider
from .audio.service import AudioAcquirer
from .audio.transcode import quality_label
from .backup import backup_database
from .card.cover import fetch_cover
from .card.fonts import CJK_FONT_FILE, FONT_FILES
from .card.layout import CardData
from .card.render import render_card, render_dry_run
from .config import Settings, get_settings
from .coverage import (
    CoverageReport,
    MissingTrack,
    compute_coverage,
    format_coverage,
    write_missing_csv,
)
from .db import Database
from .models import AudioFile, Job, Track, TrackSource, utcnow_iso
from .publish import PublishService, Renderer, track_from_file
from .queue import JobQueue
from .spotify.auth import (
    SpotifyAuth,
    build_auth_url,
    create_pkce,
    exchange_code,
)
from .spotify.client import SpotifyClient
from .spotify.matcher import MatchStep, best_match
from .spotify.poll import SpotifyPoller
from .telegram.links import fetch_platform_links
from .telegram.manual import extract_spotify_track_id
from .telegram.sender import TelegramSender

COVERAGE_FETCH_LIMIT = 20
LONG_TITLE_SUFFIX = " (Sped Up Version) [feat. Someone With a Really Long Name]"
DISK_WARN_BYTES = 2 * 1024**3
DISK_FAIL_BYTES = 200 * 1024**2
GIB = 1024**3

app = typer.Typer(
    no_args_is_help=True,
    help="Spotify to Telegram channel bot.",
)


@dataclass
class CliContext:
    """Services shared by CLI commands; the Telegram bot is created on demand."""

    settings: Settings
    db: Database
    http: httpx.AsyncClient
    auth: SpotifyAuth
    spotify: SpotifyClient
    providers: list[AudioProvider]
    acquirer: AudioAcquirer
    queue: JobQueue
    renderer: Renderer = render_card
    _sender: TelegramSender | None = field(default=None, repr=False)
    _bot: Bot | None = field(default=None, repr=False)

    async def open(self) -> None:
        await self.db.connect()
        await self.db.migrate()

    async def close(self) -> None:
        try:
            if self._bot is not None:
                await self._bot.session.close()
                self._bot = None
                self._sender = None
        finally:
            try:
                await self.http.aclose()
            finally:
                await self.db.close()

    @property
    def sender(self) -> TelegramSender:
        """Build the aiogram Bot only when a command really publishes."""
        if self._sender is None:
            self._bot = _make_bot(self.settings)
            self._sender = TelegramSender(self._bot, self.http, self.settings)
        return self._sender

    def poller(self) -> SpotifyPoller:
        return SpotifyPoller(self.db, self.spotify, self.settings)


def _make_bot(settings: Settings) -> Bot:
    """Build a Bot against the local Bot API when configured."""
    token = settings.tg_bot_token.get_secret_value()
    if settings.use_local_bot_api:
        session = AiohttpSession(
            api=TelegramAPIServer.from_base(settings.local_bot_api_url)
        )
        return Bot(token=token, session=session)
    return Bot(token=token)


def build_context() -> CliContext:
    """Create settings, database, HTTP, Spotify, providers and the queue."""
    settings = get_settings()
    http = httpx.AsyncClient(timeout=30.0, follow_redirects=True)
    db = Database(settings.db_path)
    auth = SpotifyAuth(db, settings, http)

    async def token(*, force: bool = False) -> str:
        return await auth.ensure_token(force=force)

    spotify = SpotifyClient(http, token)

    async def urls_for_track(track: Track) -> list[str]:
        if not track.spotify_url:
            return []
        links = await fetch_platform_links(track.spotify_url, http)
        return [url for url in (links.tidal, links.qobuz, links.deezer) if url]

    providers = build_providers(
        db, settings, settings.state_dir / "tmp", urls_for_track
    )
    acquirer = AudioAcquirer(
        db,
        providers,
        settings.inbox_dir,
        ytdlp_duration_tolerance_s=settings.ytdlp_duration_tolerance_s,
    )
    return CliContext(
        settings=settings,
        db=db,
        http=http,
        auth=auth,
        spotify=spotify,
        providers=providers,
        acquirer=acquirer,
        queue=JobQueue(db),
    )


def _error_text(exc: Exception) -> str:
    """Keep settings errors useful without echoing secret input values."""
    if isinstance(exc, ValidationError):
        fields = sorted(
            {
                ".".join(str(part) for part in error.get("loc", ())) or "<root>"
                for error in exc.errors()
            }
        )
        return "invalid configuration: " + ", ".join(fields)
    return str(exc)


def _execute(action: Callable[[CliContext], Awaitable[None]]) -> None:
    """Run one async command with a fresh context and clean error reporting."""
    try:
        ctx = build_context()
    except Exception as exc:
        typer.echo(f"error: {_error_text(exc)}", err=True)
        raise typer.Exit(code=1) from exc

    try:
        asyncio.run(_run_action(ctx, action))
    except typer.Exit:
        raise
    except Exception as exc:
        typer.echo(f"error: {_error_text(exc)}", err=True)
        raise typer.Exit(code=1) from exc


async def _run_action(
    ctx: CliContext, action: Callable[[CliContext], Awaitable[None]]
) -> None:
    try:
        await ctx.open()
        await action(ctx)
    finally:
        await ctx.close()


# ---------------------------------------------------------------------------
# Spotify auth and polling
# ---------------------------------------------------------------------------


@app.command("auth")
def auth_command() -> None:
    """Run the one-time Spotify PKCE authorization."""
    _execute(_auth)


async def _auth(ctx: CliContext) -> None:
    pkce = create_pkce()
    state = secrets.token_urlsafe(16)
    typer.echo("Open this URL in a browser and approve access:")
    typer.echo(build_auth_url(ctx.settings, state, pkce))
    raw = typer.prompt("Paste the full redirect URL (or just the code)")
    code = _auth_code(raw, state)
    tokens = await exchange_code(ctx.settings, code, pkce.verifier, ctx.http)
    await ctx.auth.save_tokens(tokens)
    ctx.db.restrict_permissions()
    typer.echo("Spotify tokens saved. The refresh token survives restarts.")
    if not tokens.refresh_token:
        typer.echo(
            "warning: Spotify returned no refresh token; run `bot auth` again.",
            err=True,
        )


def _auth_code(raw: str, expected_state: str) -> str:
    """Extract an authorization code from a redirect URL, or accept a raw code."""
    text = raw.strip().strip("'\"")
    if not text:
        raise ValueError("authorization code is empty")

    if "code=" in text or text.lower().startswith("http"):
        query = parse_qs(urlparse(text).query)
        errors = query.get("error")
        if errors:
            description = (query.get("error_description") or [""])[0]
            raise ValueError(f"Spotify returned {errors[0]}: {description}")
        code = (query.get("code") or [""])[0].strip()
        state = (query.get("state") or [""])[0].strip()
        if state and state != expected_state:
            raise ValueError(
                "authorization state does not match; restart `bot auth`"
            )
        if not code:
            raise ValueError("the redirect URL has no code parameter")
        return code
    return text


@app.command("poll")
def poll_command() -> None:
    """Poll Spotify once and enqueue new tracks."""
    _execute(_poll)


async def _poll(ctx: CliContext) -> None:
    result = await ctx.poller().poll(ctx.settings.active_channel_id)
    typer.echo(
        f"PollResult(added={result.added}, updated={result.updated}, "
        f"enqueued={result.enqueued}, cancelled={result.cancelled})"
    )


# ---------------------------------------------------------------------------
# Local inbox scan
# ---------------------------------------------------------------------------


@app.command("scan")
def scan_command() -> None:
    """Index audio files from the inbox."""
    _execute(_scan)


async def _scan(ctx: CliContext) -> None:
    existing = {file.path: file for file in await ctx.db.get_files()}
    count = 0
    skipped = 0
    for path in sorted(ctx.settings.inbox_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in AUDIO_EXTENSIONS:
            continue
        try:
            analyzed = analyze_file(path, source="local")
        except (OSError, ValueError) as exc:
            typer.echo(f"[skip] {path}: {exc}")
            skipped += 1
            continue
        previous = existing.get(path)
        if previous is not None:
            # Re-scanning must not wipe a match or resurrect a soft-deleted row.
            analyzed = replace(
                analyzed,
                matched_spotify_id=previous.matched_spotify_id,
                created_at=previous.created_at,
                deleted_at=previous.deleted_at,
            )
        await ctx.db.upsert_file(analyzed)
        count += 1

    typer.echo(f"Indexed {count} audio file(s) from {ctx.settings.inbox_dir}")
    if skipped:
        typer.echo(f"Skipped {skipped} unreadable file(s)")


# ---------------------------------------------------------------------------
# Coverage
# ---------------------------------------------------------------------------


@app.command("coverage")
def coverage_command(
    fetch: bool = typer.Option(False, "--fetch", help="Try to acquire missing audio."),
    csv: bool = typer.Option(False, "--csv", help="Write STATE/reports/missing.csv."),
    as_json: bool = typer.Option(False, "--json", help="Print the report as JSON."),
    on_disk: bool = typer.Option(
        False, "--on-disk", help="Count only files that are still on disk."
    ),
    fetch_limit: int = typer.Option(
        COVERAGE_FETCH_LIMIT,
        "--fetch-limit",
        min=0,
        help="Missing tracks to try with --fetch (0 = all).",
    ),
) -> None:
    """Report Spotify library coverage."""
    _execute(
        lambda ctx: _coverage(
            ctx,
            fetch=fetch,
            csv=csv,
            as_json=as_json,
            on_disk=on_disk,
            fetch_limit=fetch_limit,
        )
    )


async def _coverage(
    ctx: CliContext,
    *,
    fetch: bool,
    csv: bool,
    as_json: bool,
    on_disk: bool,
    fetch_limit: int = COVERAGE_FETCH_LIMIT,
) -> None:
    if fetch:
        await _fetch_missing(ctx, on_disk=on_disk, limit=fetch_limit)

    report = await compute_coverage(
        ctx.db,
        ctx.settings.active_channel_id,
        target=ctx.settings.coverage_target,
        on_disk=on_disk,
    )
    csv_path: Path | None = None
    if csv:
        csv_path = write_missing_csv(
            report, ctx.settings.state_dir / "reports" / "missing.csv"
        )

    if as_json:
        payload = _coverage_json(report, csv_path)
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    typer.echo(format_coverage(report))
    if csv_path is not None:
        typer.echo(f"Missing CSV: {csv_path}")


async def _fetch_missing(
    ctx: CliContext, *, on_disk: bool, limit: int = COVERAGE_FETCH_LIMIT
) -> None:
    report = await compute_coverage(
        ctx.db,
        ctx.settings.active_channel_id,
        target=ctx.settings.coverage_target,
        on_disk=on_disk,
    )
    if not report.missing:
        return

    tracks = {
        track.spotify_id: track
        for track in await ctx.db.get_active_tracks(ctx.settings.active_channel_id)
    }
    candidates = report.missing if limit == 0 else report.missing[:limit]
    attempted = 0
    for item in candidates:
        track = tracks.get(item.spotify_id)
        if track is None:
            continue
        typer.echo(f"Fetching {item.artist} — {item.title} ...", err=True)
        await ctx.acquirer.acquire(track)
        attempted += 1
    if limit > 0 and len(report.missing) > limit:
        typer.echo(
            f"Fetch limit reached: {limit} of "
            f"{len(report.missing)} missing tracks attempted.",
            err=True,
        )
    if attempted == 0:
        typer.echo("No fetchable missing tracks.", err=True)


def _coverage_percent(report: CoverageReport) -> float:
    """Truncated percentage; coverage must never look better than it is."""
    if report.total <= 0:
        return 0.0
    tenths = report.covered * 1000 // report.total
    return tenths / 10


def _coverage_json(
    report: CoverageReport, csv_path: Path | None
) -> dict[str, Any]:
    return {
        "total": report.total,
        "covered": report.covered,
        "percent": _coverage_percent(report),
        "target": report.target,
        "target_met": report.target_met,
        "by_step": {
            "isrc": report.by_step.get(MatchStep.ISRC, 0),
            "normalized": report.by_step.get(MatchStep.NORMALIZED, 0),
            "fuzzy": report.by_step.get(MatchStep.FUZZY, 0),
        },
        "posted": report.posted,
        "missing": [_missing_json(item) for item in report.missing],
        "csv_path": str(csv_path) if csv_path is not None else None,
        "match_metrics": _metrics_json(report),
    }


def _missing_json(item: MissingTrack) -> dict[str, Any]:
    return {
        "spotify_id": item.spotify_id,
        "isrc": item.isrc,
        "title": item.title,
        "artist": item.artist,
        "album": item.album,
        "year": item.year,
        "duration_ms": item.duration_ms,
        "spotify_url": item.spotify_url,
        "reason": item.reason,
        "reason_code": item.reason_code,
        "top_candidate_path": item.top_candidate_path,
        "top_candidate_score": item.top_candidate_score,
        "duration_diff_s": item.duration_diff_s,
        "query": item.query,
        "attempted_sources": list(item.attempted_sources),
        "top_candidates": [candidate.to_dict() for candidate in item.candidates],
        "source": item.source,
        "actual": {
            "codec": item.actual_codec,
            "bitrate": item.actual_bitrate,
            "duration_s": item.actual_duration_s,
            "sample_rate": item.actual_sample_rate,
        },
    }


def _metrics_json(report: CoverageReport) -> dict[str, Any] | None:
    metrics = report.metrics
    if metrics is None:
        return None
    return {
        "attempted": metrics.attempted,
        "matched": metrics.matched,
        "missing": metrics.missing,
        "match_rate": round(metrics.match_rate, 3),
        "missing_rate": round(metrics.missing_rate, 3),
        "wrong_match_rate": metrics.wrong_match_rate,
        "reason_counts": metrics.reason_counts,
        "http_403": metrics.http_403,
        "http_429": metrics.http_429,
        "search_ms": {
            "p50": metrics.p50_search_ms,
            "p95": metrics.p95_search_ms,
        },
        "download_ms": {
            "p50": metrics.p50_download_ms,
            "p95": metrics.p95_download_ms,
        },
    }


# ---------------------------------------------------------------------------
# Card previews
# ---------------------------------------------------------------------------


@app.command("render")
def render_command(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Render preview cards without sending anything."
    ),
    target: str | None = typer.Argument(
        None, help="Spotify track URL/id or a local audio file."
    ),
    out: Path | None = typer.Option(  # noqa: B008 - Typer reads the call at import time
        None, "--out", help="Output directory (default STATE/preview)."
    ),
) -> None:
    """Render card previews."""
    if not dry_run:
        typer.echo(
            "render only supports --dry-run; publishing runs under `bot run`.",
            err=True,
        )
        raise typer.Exit(code=1)
    _execute(lambda ctx: _render_preview(ctx, target, out))


async def _render_preview(
    ctx: CliContext, target: str | None, out: Path | None
) -> None:
    out_dir = out if out is not None else ctx.settings.state_dir / "preview"
    if target is None:
        paths = render_dry_run(ctx.settings.fonts_dir, out_dir)
    else:
        card = await _card_for_target(ctx, target)
        variants = [
            card,
            replace(card, title=f"{card.title}{LONG_TITLE_SUFFIX}"),
            replace(card, cover_path=None, explicit=False),
        ]
        paths = render_dry_run(ctx.settings.fonts_dir, out_dir, fixtures=variants)
    for path in paths:
        typer.echo(str(path))


async def _card_for_target(ctx: CliContext, target: str) -> CardData:
    track_id = extract_spotify_track_id(target)
    if track_id is not None:
        track = await _load_track(ctx, track_id, persist=False)
        source = await ctx.db.get_primary_source(track_id)
        position = (
            source.position
            if source is not None and source.position
            else await ctx.db.count_posts(ctx.settings.active_channel_id) + 1
        )
        files = _live_files(await ctx.db.get_files())
        quality = _quality_for_track(track, files)
        return await _card_data_for_track(
            ctx, track, source=source, position=position, quality=quality
        )

    path = Path(target).expanduser()
    if not path.is_file():
        raise ValueError(f"not a Spotify URL or existing audio file: {target}")
    if path.suffix.lower() not in AUDIO_EXTENSIONS:
        raise ValueError(f"unsupported audio extension: {path.suffix}")
    file = analyze_file(path)
    track = track_from_file(file)
    return await _card_data_for_track(
        ctx, track, source=None, position=1, quality=quality_label(file)
    )


# ---------------------------------------------------------------------------
# Backfill preview
# ---------------------------------------------------------------------------


@app.command("backfill")
def backfill_command(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Render cards without publishing them."
    ),
    limit: int = typer.Option(3, "--limit", min=1, help="How many cards to render."),
) -> None:
    """Inspect or run the backfill queue."""
    if not dry_run:
        typer.echo(
            "backfill only supports --dry-run; scheduled backfill runs under "
            "`bot run`.",
            err=True,
        )
        raise typer.Exit(code=1)
    _execute(lambda ctx: _backfill_dry_run(ctx, limit))


async def _backfill_dry_run(ctx: CliContext, limit: int) -> None:
    rows = await ctx.db.fetch_all(
        """
        SELECT * FROM jobs
        WHERE channel_id=? AND status='pending' AND kind='backfill'
          AND (available_at IS NULL OR available_at <= ?)
        ORDER BY priority DESC, order_key ASC, created_at ASC, id ASC
        LIMIT ?
        """,
        (ctx.settings.active_channel_id, utcnow_iso(), limit),
    )
    if not rows:
        typer.echo("No pending backfill jobs.")
        return

    out_dir = ctx.settings.state_dir / "preview"
    files = _live_files(await ctx.db.get_files())
    for row in rows:
        job = _job_from_row(row)
        path = await _render_job_card(
            ctx,
            job,
            out_dir,
            f"backfill-{job.id if job.id is not None else 'job'}.png",
            files,
        )
        typer.echo(str(path))


# ---------------------------------------------------------------------------
# Publish one job
# ---------------------------------------------------------------------------


@app.command("publish")
def publish_command(
    once: bool = typer.Option(False, "--once", help="Publish one job and exit."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Render the card without sending anything."
    ),
    spotify: str | None = typer.Option(
        None, "--spotify", metavar="ID|URL", help="Publish this Spotify track."
    ),
) -> None:
    """Publish one queued track."""
    if not once:
        typer.echo(
            "publish requires --once; continuous publishing runs under `bot run`.",
            err=True,
        )
        raise typer.Exit(code=1)
    _execute(lambda ctx: _publish(ctx, dry_run=dry_run, spotify=spotify))


async def _publish(
    ctx: CliContext, *, dry_run: bool, spotify: str | None
) -> None:
    track_id = _spotify_track_id(spotify) if spotify is not None else None

    if dry_run:
        if track_id is not None:
            track = await _load_track(ctx, track_id, persist=False)
            path = await _render_track_preview(
                ctx,
                track,
                ctx.settings.state_dir
                / "preview"
                / f"publish-{_safe_name(track_id)}.png",
            )
        else:
            job = await _next_pending_job(ctx)
            if job is None:
                typer.echo("No pending jobs.")
                return
            files = _live_files(await ctx.db.get_files())
            path = await _render_job_card(
                ctx,
                job,
                ctx.settings.state_dir / "preview",
                f"publish-{job.id if job.id is not None else 'job'}.png",
                files,
            )
        typer.echo(f"Dry run: {path}")
        return

    if track_id is not None:
        track = await _load_track(ctx, track_id, persist=True)
        existing = await ctx.db.get_post(
            ctx.settings.active_channel_id, spotify_id=track.spotify_id
        )
        if existing is not None:
            typer.echo(f"Already posted: {existing.post_key}")
            return
        job_id = await ctx.queue.enqueue_manual(
            ctx.settings.active_channel_id,
            track.spotify_id,
            None,
            None,
        )
        job = await _claim_pending_job(ctx, job_id)
        if job is None:
            typer.echo(f"No pending job for {track.spotify_id}.")
            return
    else:
        job = await ctx.queue.claim(ctx.settings.active_channel_id)
        if job is None:
            typer.echo("No pending jobs.")
            return

    service = PublishService(
        db=ctx.db,
        acquirer=ctx.acquirer,
        renderer=ctx.renderer,
        sender=ctx.sender,
        settings=ctx.settings,
        http=ctx.http,
        queue=ctx.queue,
    )
    post = await service.publish_job(job)
    await _mark_publish_cadence(ctx)
    typer.echo(
        f"Published {post.post_key} "
        f"(photo {post.photo_message_id}, audio {post.audio_message_id})"
    )


async def _mark_publish_cadence(ctx: CliContext) -> None:
    """Make the scheduler wait its normal interval after a CLI publish.

    ``publish --once`` can run in a separate container while the scheduler is
    live. Without this, the next publish tick sees no cadence state and posts
    a second job immediately after the manual production check.
    """
    now = time.time()
    channel_id = ctx.settings.active_channel_id
    for name in ("last_backfill_at", "last_steady_at"):
        await ctx.db.set_state(f"{name}:{channel_id}", now)


async def _next_pending_job(ctx: CliContext) -> Job | None:
    row = await ctx.db.fetch_one(
        """
        SELECT * FROM jobs
        WHERE channel_id=? AND status='pending'
          AND (available_at IS NULL OR available_at <= ?)
        ORDER BY priority DESC, order_key ASC, created_at ASC, id ASC
        LIMIT 1
        """,
        (ctx.settings.active_channel_id, utcnow_iso()),
    )
    return _job_from_row(row) if row is not None else None


async def _claim_pending_job(ctx: CliContext, job_id: int) -> Job | None:
    """Claim a specific job for ``publish --spotify``.

    The normal queue claim takes the highest-priority due job, which could be a
    different manual drop. This keeps the selection tied to the requested id.
    """
    row = None
    async with ctx.db.transaction():
        row = await ctx.db.fetch_one(
            "SELECT * FROM jobs WHERE id=? AND status='pending'", (job_id,)
        )
        if row is None:
            return None
        await ctx.db.execute(
            "UPDATE jobs SET status='processing', updated_at=? "
            "WHERE id=? AND status='pending'",
            (utcnow_iso(), job_id),
        )
    row["status"] = "processing"
    return _job_from_row(row)


# ---------------------------------------------------------------------------
# Doctor
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    """One doctor check line."""

    name: str
    ok: bool
    detail: str
    warning: bool = False


@app.command("doctor")
def doctor_command() -> None:
    """Check configuration, directories, tools, database and disk."""
    try:
        settings = get_settings()
    except Exception as exc:
        typer.echo(f"[fail] config: {_error_text(exc)}", err=True)
        typer.echo("Doctor: 0 ok, 0 warning(s), 1 failure(s)", err=True)
        raise typer.Exit(code=1) from exc

    try:
        checks = asyncio.run(_doctor_checks(settings))
    except Exception as exc:
        typer.echo(f"error: {_error_text(exc)}", err=True)
        raise typer.Exit(code=1) from exc

    _print_checks(checks)
    if any(not check.ok for check in checks):
        raise typer.Exit(code=1)


async def _doctor_checks(settings: Settings) -> list[Check]:
    checks = [
        _settings_check(settings),
        _directory_check("inbox dir", settings.inbox_dir),
        _directory_check("state dir", settings.state_dir),
        _directory_check("fonts dir", settings.fonts_dir, writable=False),
        _fonts_check(settings.fonts_dir),
        _tool_check("ffmpeg", required=True),
        _tool_check("yt-dlp", required="ytdlp" in settings.provider_order),
        _tool_check("deno", required="ytdlp" in settings.provider_order),
        _cookies_check(settings),
        await _database_check(settings),
        await _check_channel_admin(settings),
        _disk_check(settings.state_dir),
    ]
    return checks


def _settings_check(settings: Settings) -> Check:
    if settings.active_channel_id == 0:
        return Check("config", False, "active channel id is 0")
    mode = "PROD" if settings.prod_enabled else "test"
    detail = f"active channel {settings.active_channel_id} ({mode})"
    if settings.prod_enabled:
        detail += "; PROD_ENABLED is on"
    return Check("config", True, detail)


def _directory_check(name: str, path: Path, *, writable: bool = True) -> Check:
    try:
        if not path.exists():
            return Check(name, False, f"missing: {path}")
        if not path.is_dir():
            return Check(name, False, f"not a directory: {path}")
        if not os.access(path, os.R_OK):
            return Check(name, False, f"not readable: {path}")
        if writable and not os.access(path, os.W_OK):
            return Check(name, False, f"not writable: {path}")
    except OSError as exc:
        return Check(name, False, f"{path}: {exc}")
    return Check(name, True, str(path))


def _fonts_check(fonts_dir: Path) -> Check:
    required = [*FONT_FILES.values(), CJK_FONT_FILE]
    missing = [
        filename for filename in required if not (fonts_dir / filename).is_file()
    ]
    if missing:
        return Check("fonts", False, "missing: " + ", ".join(missing))
    try:
        for filename in required:
            ImageFont.truetype(str(fonts_dir / filename), 24)
    except OSError as exc:
        return Check("fonts", False, f"unreadable font: {exc}")

    material = fonts_dir / "MaterialSymbolsRounded.ttf"
    if not material.is_file():
        return Check(
            "fonts",
            True,
            f"{len(FONT_FILES)} Inter faces + Noto CJK; Material Symbols missing",
            warning=True,
        )
    return Check(
        "fonts",
        True,
        f"{len(FONT_FILES)} Inter faces + Noto CJK + Material Symbols",
    )


def _find_executable(name: str) -> str | None:
    return shutil.which(name)


def _tool_check(name: str, *, required: bool) -> Check:
    path = _find_executable(name)
    if path is not None:
        return Check(name, True, path)
    if required:
        return Check(name, False, f"{name} not found on PATH")
    return Check(
        name, True, f"{name} not found on PATH (not configured)", warning=True
    )


def _cookies_check(settings: Settings) -> Check:
    """Validate the yt-dlp cookie file without printing any secret value."""
    if "ytdlp" not in settings.provider_order:
        return Check("yt-dlp cookies", True, "not required by provider order")
    path = settings.ytdlp_cookies_file
    if path is None:
        return Check(
            "yt-dlp cookies",
            True,
            "not configured; a datacenter IP may be asked to sign in",
            warning=True,
        )
    path = Path(path)
    if not path.is_file():
        return Check("yt-dlp cookies", False, f"missing: {path}")
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return Check("yt-dlp cookies", False, f"cannot read {path}: {exc}")
    names: set[str] = set()
    for line in raw_lines:
        line = line.removeprefix("#HttpOnly_")
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 6:
            names.add(parts[5])
    if not names:
        return Check("yt-dlp cookies", False, f"no Netscape cookies in {path}")
    missing_login = "LOGIN_INFO" not in names
    missing_sapisid = not any(
        name in {"SAPISID", "__Secure-3PAPISID", "__Secure-1PAPISID"}
        for name in names
    )
    if missing_login or missing_sapisid:
        detail = f"{len(names)} cookies"
        if missing_login:
            detail += ", no LOGIN_INFO (not logged in)"
        if missing_sapisid:
            detail += ", no SAPISID"
        return Check("yt-dlp cookies", True, detail, warning=True)
    return Check("yt-dlp cookies", True, f"{len(names)} cookies, authenticated session")


async def _database_check(settings: Settings) -> Check:
    db = Database(settings.db_path)
    try:
        await db.connect()
        await db.migrate()
        version = await db.scalar(
            "SELECT COALESCE(MAX(version), 0) FROM schema_version"
        )
        tracks = await db.scalar("SELECT COUNT(*) FROM tracks")
        return Check(
            "database",
            True,
            f"{settings.db_path} (schema v{version}, {tracks} tracks)",
        )
    except Exception as exc:  # noqa: BLE001 - report the failure as a check
        return Check("database", False, f"{settings.db_path}: {exc}")
    finally:
        await db.close()


async def _check_channel_admin(settings: Settings) -> Check:
    token = settings.tg_bot_token.get_secret_value()
    if not token:
        return Check(
            "channel admin", True, "skipped: no bot token", warning=True
        )
    try:
        bot = _make_bot(settings)
    except Exception as exc:  # noqa: BLE001 - any invalid token is a check failure
        return Check("channel admin", False, f"invalid bot token: {exc}")
    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(
            chat_id=settings.active_channel_id, user_id=me.id
        )
        status = member.status
        if status not in (
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.CREATOR,
        ):
            return Check(
                "channel admin",
                False,
                f"bot {me.id} is {status} in {settings.active_channel_id}",
            )
        if getattr(member, "can_post_messages", None) is False:
            return Check(
                "channel admin",
                False,
                f"bot {me.id} is an administrator without post permission",
            )
        if getattr(member, "can_delete_messages", None) is False:
            return Check(
                "channel admin",
                False,
                f"bot {me.id} is an administrator without delete permission",
            )
        handle = f"@{me.username}" if me.username else str(me.id)
        return Check(
            "channel admin",
            True,
            f"{handle} can post in {settings.active_channel_id}",
        )
    except TelegramNetworkError as exc:
        return Check(
            "channel admin",
            True,
            f"could not verify: {exc}",
            warning=True,
        )
    except TelegramAPIError as exc:
        return Check("channel admin", False, f"Telegram API error: {exc}")
    except Exception as exc:  # noqa: BLE001 - offline setup is only a warning
        return Check(
            "channel admin",
            True,
            f"could not verify: {exc}",
            warning=True,
        )
    finally:
        await bot.session.close()


def _disk_check(path: Path) -> Check:
    try:
        usage = shutil.disk_usage(path)
    except OSError as exc:
        return Check("disk", False, f"cannot stat {path}: {exc}")
    free = usage.free
    detail = f"{free / GIB:.1f} GB free"
    if free < DISK_FAIL_BYTES:
        return Check("disk", False, f"{detail} (<200 MB)")
    if free < DISK_WARN_BYTES:
        return Check("disk", True, f"{detail} (<2 GB)", warning=True)
    return Check("disk", True, detail)


def _print_checks(checks: list[Check]) -> None:
    for check in checks:
        if not check.ok:
            label = "fail"
        elif check.warning:
            label = "warn"
        else:
            label = "ok"
        typer.echo(f"[{label}] {check.name}: {check.detail}")
    ok_count = sum(1 for check in checks if check.ok and not check.warning)
    warn_count = sum(1 for check in checks if check.ok and check.warning)
    fail_count = sum(1 for check in checks if not check.ok)
    typer.echo(
        f"Doctor: {ok_count} ok, {warn_count} warning(s), "
        f"{fail_count} failure(s)"
    )


# ---------------------------------------------------------------------------
# Backup and bot process
# ---------------------------------------------------------------------------


@app.command("backup")
def backup_command() -> None:
    """Back up the SQLite database."""
    _execute(_backup)


async def _backup(ctx: CliContext) -> None:
    target = await asyncio.to_thread(
        backup_database,
        ctx.settings.db_path,
        ctx.settings.state_dir / "backup",
        7,
    )
    await ctx.db.set_state("last_backup_at", utcnow_iso())
    typer.echo(f"Backup written: {target}")


def _load_run_bot() -> Callable[[Settings], None]:
    """Import the bot wiring lazily; Task 10 owns that module."""
    from .telegram.bot import run_bot

    return run_bot


@app.command("run")
def run_command() -> None:
    """Start the scheduler, Telegram polling and the publish loop."""
    try:
        settings = get_settings()
    except Exception as exc:
        typer.echo(f"error: {_error_text(exc)}", err=True)
        raise typer.Exit(code=1) from exc

    try:
        run_bot = _load_run_bot()
    except ImportError as exc:
        typer.echo(f"error: bot wiring is not available: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    run_bot(settings)


# ---------------------------------------------------------------------------
# Shared card helpers
# ---------------------------------------------------------------------------


def _live_files(files: list[AudioFile]) -> list[AudioFile]:
    return [file for file in files if file.deleted_at is None]


def _quality_for_track(track: Track, files: list[AudioFile]) -> str | None:
    match = best_match(track, files) if files else None
    return quality_label(match.file) if match is not None else None


async def _render_job_card(
    ctx: CliContext,
    job: Job,
    out_dir: Path,
    name: str,
    files: list[AudioFile],
) -> Path:
    if job.spotify_id:
        track = await _load_track(ctx, job.spotify_id, persist=False)
        source = await ctx.db.get_primary_source(track.spotify_id)
        quality = _quality_for_track(track, files)
    elif job.file_path is not None:
        file = analyze_file(job.file_path)
        track = track_from_file(file)
        source = None
        quality = quality_label(file)
    else:
        raise ValueError(f"job {job.id} has neither a Spotify track nor a file")

    position = (
        source.position
        if source is not None and source.position
        else await ctx.db.count_posts(job.channel_id) + 1
    )
    return await _render_card(
        ctx,
        track,
        out_dir / name,
        source=source,
        position=position,
        quality=quality,
    )


async def _render_track_preview(
    ctx: CliContext, track: Track, out_path: Path
) -> Path:
    source = (
        await ctx.db.get_primary_source(track.spotify_id)
        if track.spotify_id
        else None
    )
    position = (
        source.position
        if source is not None and source.position
        else await ctx.db.count_posts(ctx.settings.active_channel_id) + 1
    )
    files = _live_files(await ctx.db.get_files())
    return await _render_card(
        ctx,
        track,
        out_path,
        source=source,
        position=position,
        quality=_quality_for_track(track, files),
    )


async def _render_card(
    ctx: CliContext,
    track: Track,
    out_path: Path,
    *,
    source: TrackSource | None,
    position: int,
    quality: str | None,
) -> Path:
    data = await _card_data_for_track(
        ctx, track, source=source, position=position, quality=quality
    )
    return ctx.renderer(data, ctx.settings.fonts_dir, out_path)


async def _card_data_for_track(
    ctx: CliContext,
    track: Track,
    *,
    source: TrackSource | None,
    position: int,
    quality: str | None,
) -> CardData:
    cover = await fetch_cover(
        track, ctx.http, ctx.settings.state_dir / "cache" / "covers"
    )
    return CardData(
        title=track.title or "Без названия",
        artist=track.artist or "Неизвестный исполнитель",
        album=track.album,
        year=track.year,
        duration_s=(
            track.duration_ms // 1000
            if track.duration_ms is not None
            else None
        ),
        explicit=track.explicit,
        cover_path=cover,
        source_icon=_source_icon(source),
        source_name=(
            source.collection_name
            if source is not None and source.collection_name
            else "Из канала"
        ),
        track_position=position,
        track_number=track.track_number,
        total_tracks=track.total_tracks,
        disc_number=track.disc_number,
        album_type=track.album_type,
        quality_label=quality,
    )


def _source_icon(source: TrackSource | None) -> str:
    if source is None or source.collection_type == "manual":
        return "download"
    if source.collection_type == "liked":
        return "favorite"
    return "queue_music"


async def _load_track(
    ctx: CliContext, track_id: str, *, persist: bool
) -> Track:
    row = await ctx.db.fetch_one(
        "SELECT * FROM tracks WHERE spotify_id=?", (track_id,)
    )
    if row is not None:
        return _track_from_row(row)
    track = await ctx.spotify.get_track(track_id)
    if persist:
        await ctx.db.upsert_track(track)
    return track


def _spotify_track_id(value: str) -> str:
    text = value.strip()
    track_id = extract_spotify_track_id(text)
    if track_id is not None:
        return track_id
    if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", text):
        return text
    raise ValueError(f"not a Spotify track id or URL: {value}")


def _safe_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-")
    return cleaned[:80] or "track"


def _track_from_row(row: dict[str, Any]) -> Track:
    return Track(
        spotify_id=str(row["spotify_id"]),
        isrc=row["isrc"],
        title=row["title"],
        artist=row["artist"],
        album=row["album"],
        year=row["year"],
        duration_ms=row["duration_ms"],
        explicit=bool(row["explicit"]),
        cover_url=row["cover_url"],
        spotify_url=row["spotify_url"],
        track_number=row["track_number"],
        disc_number=row["disc_number"],
        album_type=row["album_type"],
        total_tracks=row["total_tracks"],
        added_at=row["added_at"],
        primary_source_id=row["primary_source_id"],
    )


def _job_from_row(row: dict[str, Any]) -> Job:
    return Job(
        id=row["id"],
        channel_id=row["channel_id"],
        spotify_id=row["spotify_id"],
        file_path=Path(row["file_path"]) if row["file_path"] else None,
        file_unique_id=row["file_unique_id"],
        kind=row["kind"],
        priority=row["priority"],
        status=row["status"],
        attempts=row["attempts"],
        last_error=row["last_error"],
        order_key=row["order_key"],
        raw_chat_id=row["raw_chat_id"],
        raw_message_id=row["raw_message_id"],
        available_at=row["available_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def main() -> None:
    """Console script entry point."""
    app()
