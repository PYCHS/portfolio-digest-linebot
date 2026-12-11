from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from rapidfuzz import fuzz

_PUNCT_RE = re.compile(r"[^\w\s]+", re.UNICODE)
_WS_RE = re.compile(r"\s+")


def normalize(title: str) -> str:
    # Feeds can encode the same visible headline with composed or combining
    # characters. Compose first so punctuation stripping preserves accents.
    s = unicodedata.normalize("NFC", title).lower()
    s = _PUNCT_RE.sub(" ", s)
    s = _WS_RE.sub(" ", s).strip()
    return s


@dataclass
class SeenEntry:
    title_norm: str
    first_seen: str  # ISO 8601 with tz


def load_seen(path: Path) -> list[SeenEntry]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return []
        raw = data.get("entries", [])
        if not isinstance(raw, list):
            return []
        out: list[SeenEntry] = []
        for e in raw:
            if not isinstance(e, dict):
                continue
            title_norm = e.get("title_norm")
            first_seen = e.get("first_seen")
            if isinstance(title_norm, str) and isinstance(first_seen, str):
                out.append(SeenEntry(title_norm=title_norm, first_seen=first_seen))
        return out
    except (json.JSONDecodeError, UnicodeError, OSError):
        return []


def save_seen(path: Path, entries: list[SeenEntry]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"entries": [asdict(e) for e in entries]}
    # Give each writer its own temporary file. A fixed name lets overlapping
    # runs overwrite or unlink one another's in-progress state before the
    # atomic replace, turning a safe write into a sporadic failure.
    temp_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def prune_old(entries: list[SeenEntry], now: datetime, days: int) -> list[SeenEntry]:
    cutoff = now - timedelta(days=days)
    out: list[SeenEntry] = []
    for e in entries:
        try:
            ts = datetime.fromisoformat(e.first_seen)
        except ValueError:
            continue
        if ts.tzinfo is None:
            continue
        # A future timestamp can be left behind by a bad system clock. Keeping
        # it would suppress matching headlines until that date plus the whole
        # dedup window, so treat it as corrupt state rather than fresh state.
        if cutoff <= ts <= now:
            out.append(e)
    return out


def is_duplicate(title: str, entries: list[SeenEntry], threshold: float) -> bool:
    norm = normalize(title)
    if not norm:
        return False
    cutoff_pct = threshold * 100
    for e in entries:
        if e.title_norm == norm:
            return True
        if fuzz.token_set_ratio(norm, e.title_norm) >= cutoff_pct:
            return True
    return False
