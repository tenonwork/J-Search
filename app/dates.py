"""Timestamp parsing shared by fetchers and the freshness rules.

Source APIs mix ISO strings, SQLite timestamps, epoch seconds and epoch
milliseconds. Everything is normalised to an aware UTC datetime here so the
same value compares correctly no matter which source produced it.
"""

import re
from datetime import datetime, timezone

_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")


def as_utc(value):
    """Return an aware UTC datetime, or ``None`` when the value is unusable."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)):
        seconds = float(value)
        if abs(seconds) >= 1_000_000_000_000:
            seconds /= 1000.0
        try:
            parsed = datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        text = str(value).strip()
        if not text:
            return None
        if _NUMBER_RE.fullmatch(text):
            return as_utc(float(text))
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def to_iso(value):
    """Normalise any supported timestamp to a seconds-precision UTC ISO string."""
    parsed = as_utc(value)
    if parsed is None:
        return ""
    return parsed.replace(microsecond=0).isoformat()
