"""Text and ISRC normalization used by the matching cascade.

``normalize_text`` is intentionally conservative: it removes release noise
(featured artists, remaster and radio-edit markers) but keeps version words
such as ``live``, ``acoustic`` and ``extended`` so different versions do not
collapse into the same key.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from unidecode import unidecode

# Bracketed groups, e.g. "(Radio Edit)" or "[Remastered 2011]".
_BRACKETED_GROUP = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")
# "feat. X" / "ft. X" up to the next separator or bracket. The featured artist
# is not part of the track identity, so the whole segment is dropped.
_FEATURED_ARTIST = re.compile(
    r"\b(?:feat|ft|featuring)\b\.?[^\-\u2013\u2014|/()\[\]{}]*",
    re.IGNORECASE,
)
_REMASTER = re.compile(
    r"\b(?:\d{4}\s+)?remaster(?:ed)?\b(?:\s+(?:version|edition))?(?:\s+\d{4})?\b",
    re.IGNORECASE,
)
_RADIO_EDIT = re.compile(r"\bradio\s+edit\b", re.IGNORECASE)
_APOSTROPHES = re.compile(r"['\u2019`]")
_PUNCTUATION = re.compile(r"[^\w\s]", re.UNICODE)
_ISRC_KEYS = frozenset({"tsrc", "isrc"})


def _strip_noise(text: str) -> str:
    """Remove featured artists, remaster markers and radio edits."""
    text = _FEATURED_ARTIST.sub(" ", text)
    text = _REMASTER.sub(" ", text)
    return _RADIO_EDIT.sub(" ", text)


def normalize_text(value: str) -> str:
    """Return a comparison key for an artist, title or combined string."""
    text = unidecode(value).lower()

    def _clean_group(match: re.Match[str]) -> str:
        # Strip noise inside the group but keep meaningful version words:
        # "(Live Remastered)" -> "live", "(Radio Edit)" -> "".
        inner = _strip_noise(match.group(0)[1:-1]).strip()
        if not _PUNCTUATION.sub("", inner).strip():
            return " "
        return f" {inner} "

    # Strip unbracketed featured artists before touching groups: the brackets
    # must still be present so "feat. X (Live)" cannot swallow "(Live)".
    text = _FEATURED_ARTIST.sub(" ", text)
    text = _BRACKETED_GROUP.sub(_clean_group, text)
    text = _strip_noise(text)
    text = _APOSTROPHES.sub("", text)
    text = _PUNCTUATION.sub(" ", text)
    return " ".join(text.split())


def normalize_isrc(value: str | None) -> str:
    """Canonical ISRC form: uppercase without any whitespace."""
    return "".join((value or "").split()).upper()


def extract_isrc(tags: Mapping[str, object]) -> str | None:
    """Extract an ISRC from ID3, Vorbis or MP4 freeform tags."""
    for key, value in tags.items():
        if not isinstance(key, str):
            continue
        lowered = key.strip().lower()
        if lowered not in _ISRC_KEYS and not lowered.endswith(":isrc"):
            continue
        isrc = normalize_isrc(_text_value(value))
        if isrc:
            return isrc
    return None


def _text_value(value: object) -> str | None:
    """Flatten the value shapes mutagen uses for tags."""
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", "ignore").strip() or None
    if isinstance(value, (list, tuple)):
        parts = [_text_value(item) for item in value]
        joined = ", ".join(part for part in parts if part)
        return joined or None
    frame_text = getattr(value, "text", None)
    if isinstance(frame_text, (list, tuple)):
        joined = ", ".join(str(part) for part in frame_text if str(part))
        return joined or None
    text = str(value).strip()
    return text or None
