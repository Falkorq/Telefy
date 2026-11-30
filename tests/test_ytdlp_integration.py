"""Integration: yt-dlp search failure becomes a durable coverage report."""

from __future__ import annotations

import csv
import json

import pytest

from spotify_bot.audio.providers.ytdlp import YtDlpProvider
from spotify_bot.audio.service import AudioAcquirer
from spotify_bot.coverage import compute_coverage, write_missing_csv
from spotify_bot.models import TrackSource

CHANNEL = 200


@pytest.mark.asyncio
async def test_missing_search_is_visible_in_coverage_and_csv(
    db, track, tmp_path, monkeypatch
):
    await db.upsert_track(track)
    await db.upsert_source(
        TrackSource(
            spotify_id=track.spotify_id,
            collection_type="liked",
            collection_id="liked",
            collection_name="Избранное",
        )
    )

    async def fake_run(args, timeout_s):
        assert args[-1].startswith("ytsearch5:")
        return (
            0,
            json.dumps(
                {
                    "entries": [
                        {
                            "id": "bad00000001",
                            "title": "Completely Different Song",
                            "channel": "Another Artist",
                            "duration": 216,
                            "webpage_url": "https://www.youtube.com/watch?v=bad00000001",
                        }
                    ]
                }
            ),
            "",
        )

    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.run_command", fake_run)
    provider = YtDlpProvider(
        tmp_path,
        db=db,
        search_results=5,
        retry_backoff_s=0,
    )
    acquirer = AudioAcquirer(db, [provider], tmp_path)

    assert await acquirer.acquire(track) is None

    coverage = await compute_coverage(db, CHANNEL)
    assert len(coverage.missing) == 1
    missing = coverage.missing[0]
    assert missing.reason_code == "below_threshold"
    assert missing.query == "Tame Impala - The Less I Know the Better"
    assert missing.attempted_sources == ("ytdlp",)
    assert missing.candidates
    assert missing.candidates[0].video_id == "bad00000001"

    csv_path = write_missing_csv(coverage, tmp_path / "missing.csv")
    with csv_path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["reason_code"] == "below_threshold"
    assert rows[0]["query"] == "Tame Impala - The Less I Know the Better"
    assert "bad00000001" in rows[0]["top_candidates"]


@pytest.mark.asyncio
async def test_negative_report_prevents_repeat_search(db, track, tmp_path, monkeypatch):
    await db.upsert_track(track)
    calls = 0

    async def fake_run(args, timeout_s):
        nonlocal calls
        calls += 1
        return 1, "", "ERROR: HTTP Error 403: Forbidden"

    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.run_command", fake_run)
    provider = YtDlpProvider(tmp_path, db=db, retry_backoff_s=0)
    acquirer = AudioAcquirer(db, [provider], tmp_path)

    assert await acquirer.acquire(track) is None
    assert await acquirer.acquire(track) is None

    assert calls == 1
    report = await db.get_match_report(track.spotify_id)
    assert report is not None
    assert report.reason_code.value == "download_failed"
    assert report.http_status == 403
