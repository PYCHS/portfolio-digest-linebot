from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.dedup import (
    SeenEntry,
    is_duplicate,
    load_seen,
    normalize,
    prune_old,
    save_seen,
)

UTC = timezone.utc
NOW = datetime(2026, 4, 25, 12, 0, 0, tzinfo=UTC)


def test_normalize_lowercases_strips_punctuation_and_collapses_whitespace():
    assert normalize("ACME: Q1 results — solid!") == "acme q1 results solid"
    assert normalize("  Multiple   spaces\tand\nnewlines  ") == "multiple spaces and newlines"


@pytest.mark.parametrize(
    ("composed", "decomposed"),
    [
        ("Café reports growth", "Cafe\u0301 reports growth"),
        ("가 company reports growth", "\u1100\u1161 company reports growth"),
    ],
    ids=["latin-accent", "hangul-syllable"],
)
def test_canonically_equivalent_unicode_titles_are_exact_duplicates(
    composed, decomposed
):
    assert normalize(composed) == normalize(decomposed)
    for stored, incoming in [(composed, decomposed), (decomposed, composed)]:
        seen = [SeenEntry(title_norm=normalize(stored), first_seen=NOW.isoformat())]
        assert is_duplicate(incoming, seen, threshold=1.0) is True
    # Canonical equivalence must not become general accent stripping.
    assert normalize("Café") != normalize("Cafe")


def test_is_duplicate_exact_match():
    seen = [SeenEntry(title_norm=normalize("ACME Q1 results"), first_seen=NOW.isoformat())]
    assert is_duplicate("ACME Q1 results", seen, threshold=0.85) is True


def test_is_duplicate_near_match_above_threshold():
    seen = [SeenEntry(title_norm=normalize("ACME Q1 results in line with guidance"), first_seen=NOW.isoformat())]
    # Reordered tokens — token_set_ratio should rate them high
    assert is_duplicate("In line with guidance: ACME Q1 results", seen, threshold=0.85) is True


def test_is_duplicate_distinct_titles_below_threshold():
    seen = [SeenEntry(title_norm=normalize("ACME Q1 results"), first_seen=NOW.isoformat())]
    assert is_duplicate("Beta Capital appoints new CFO", seen, threshold=0.85) is False


def test_is_duplicate_against_empty_seen_list():
    assert is_duplicate("Anything goes", [], threshold=0.85) is False


def test_prune_old_drops_entries_beyond_window():
    fresh = SeenEntry(title_norm="fresh", first_seen=(NOW - timedelta(days=1)).isoformat())
    stale = SeenEntry(title_norm="stale", first_seen=(NOW - timedelta(days=4)).isoformat())
    out = prune_old([fresh, stale], now=NOW, days=3)
    assert [e.title_norm for e in out] == ["fresh"]


@pytest.mark.parametrize(
    ("days_ago", "microseconds", "retained"),
    [
        (3, -1, False),
        (3, 0, True),
        (3, 1, True),
        (0, -1, True),
        (0, 0, True),
        (0, 1, False),
    ],
)
def test_prune_old_window_boundaries_compare_instants_across_timezones(
    days_ago, microseconds, retained
):
    timestamp = NOW - timedelta(days=days_ago) + timedelta(microseconds=microseconds)
    candidate = SeenEntry(
        title_norm="boundary",
        first_seen=timestamp.astimezone(timezone(timedelta(hours=8))).isoformat(),
    )
    fresh = SeenEntry(title_norm="fresh", first_seen=NOW.isoformat())

    out = prune_old([candidate, fresh], now=NOW, days=3)

    assert out == ([candidate, fresh] if retained else [fresh])


def test_prune_old_skips_corrupt_timestamps():
    good = SeenEntry(title_norm="good", first_seen=NOW.isoformat())
    bad = SeenEntry(title_norm="bad", first_seen="not-a-date")
    out = prune_old([good, bad], now=NOW, days=3)
    assert [e.title_norm for e in out] == ["good"]


def test_prune_old_skips_timestamp_without_timezone():
    good = SeenEntry(title_norm="good", first_seen=NOW.isoformat())
    naive = SeenEntry(title_norm="naive", first_seen="2026-04-25T12:00:00")

    out = prune_old([good, naive], now=NOW, days=3)

    assert [e.title_norm for e in out] == ["good"]


def test_prune_old_skips_future_timestamps():
    good = SeenEntry(title_norm="good", first_seen=NOW.isoformat())
    future = SeenEntry(
        title_norm="future",
        first_seen=(NOW + timedelta(days=1)).isoformat(),
    )

    out = prune_old([good, future], now=NOW, days=3)

    assert [e.title_norm for e in out] == ["good"]


def test_save_and_load_round_trip(tmp_path):
    entries = [
        SeenEntry(title_norm="acme q1 results", first_seen=NOW.isoformat()),
        SeenEntry(title_norm="beta cfo appointed", first_seen=NOW.isoformat()),
    ]
    p = tmp_path / "seen.json"
    save_seen(p, entries)
    reloaded = load_seen(p)
    assert reloaded == entries


def test_save_failure_preserves_existing_seen_file(tmp_path, monkeypatch):
    p = tmp_path / "seen.json"
    original = '{"entries": [{"title_norm": "old", "first_seen": "2026-04-25T12:00:00+00:00"}]}'
    p.write_text(original, encoding="utf-8")

    def fail_replace(_self: Path, _target: Path) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(Path, "replace", fail_replace)
    entries = [SeenEntry(title_norm="new", first_seen=NOW.isoformat())]

    with pytest.raises(OSError, match="simulated replace failure"):
        save_seen(p, entries)

    assert p.read_text(encoding="utf-8") == original
    assert list(tmp_path.glob(".seen.json.*.tmp")) == []


@pytest.mark.parametrize("existing_file", [False, True])
def test_partial_write_failure_preserves_seen_state(
    tmp_path, monkeypatch, existing_file
):
    p = tmp_path / "seen.json"
    original = b'{"entries": []}\n'
    if existing_file:
        p.write_bytes(original)
    attempted_paths = []

    def fail_write(self: Path, _data: str, **_kwargs) -> int:
        attempted_paths.append(self)
        self.write_bytes(b'{"entries": [')
        raise OSError("simulated disk full")

    monkeypatch.setattr(Path, "write_text", fail_write)

    with pytest.raises(OSError, match="simulated disk full"):
        save_seen(p, [SeenEntry(title_norm="new", first_seen=NOW.isoformat())])

    assert len(attempted_paths) == 1
    assert attempted_paths[0] != p
    assert attempted_paths[0].parent == tmp_path
    assert not attempted_paths[0].exists()
    if existing_file:
        assert p.read_bytes() == original
    else:
        assert not p.exists()


def test_save_does_not_reuse_another_writers_temp_file(tmp_path):
    p = tmp_path / "seen.json"
    other_writer_temp = tmp_path / ".seen.json.tmp"
    other_writer_temp.write_text("in progress", encoding="utf-8")
    entries = [SeenEntry(title_norm="new", first_seen=NOW.isoformat())]

    save_seen(p, entries)

    assert load_seen(p) == entries
    assert other_writer_temp.read_text(encoding="utf-8") == "in progress"


def test_load_seen_returns_empty_for_missing_file(tmp_path):
    assert load_seen(tmp_path / "does_not_exist.json") == []


def test_load_seen_recovers_from_corrupt_json(tmp_path):
    p = tmp_path / "seen.json"
    p.write_text("{not valid json", encoding="utf-8")
    assert load_seen(p) == []


def test_load_seen_recovers_from_invalid_utf8(tmp_path):
    p = tmp_path / "seen.json"
    p.write_bytes(b'{"entries": [\xff]}')
    assert load_seen(p) == []


@pytest.mark.parametrize("content", ["null", "[]", '"unexpected"'])
def test_load_seen_recovers_from_non_object_json(tmp_path, content):
    p = tmp_path / "seen.json"
    p.write_text(content, encoding="utf-8")
    assert load_seen(p) == []


def test_load_seen_recovers_from_non_list_entries(tmp_path):
    p = tmp_path / "seen.json"
    p.write_text('{"entries": null}', encoding="utf-8")
    assert load_seen(p) == []


def test_load_seen_skips_entries_with_wrong_field_types(tmp_path):
    p = tmp_path / "seen.json"
    p.write_text(
        '{"entries": ['
        '{"title_norm": "valid", "first_seen": "2026-04-25T12:00:00+00:00"},'
        '{"title_norm": 123, "first_seen": "2026-04-25T12:00:00+00:00"},'
        '{"title_norm": "bad-date-type", "first_seen": 123}'
        ']}',
        encoding="utf-8",
    )
    assert load_seen(p) == [
        SeenEntry(title_norm="valid", first_seen="2026-04-25T12:00:00+00:00")
    ]


def test_load_seen_skips_malformed_entries(tmp_path):
    p = tmp_path / "seen.json"
    p.write_text(
        '{"entries": [{"title_norm": "ok", "first_seen": "2026-04-25T12:00:00+00:00"},'
        '{"junk": true}]}',
        encoding="utf-8",
    )
    out = load_seen(p)
    assert len(out) == 1
    assert out[0].title_norm == "ok"
