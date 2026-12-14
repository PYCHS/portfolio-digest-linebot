"""Manually-maintained market quotes for the holdings (M12).

There is no dependable free quote feed for the corporate bonds in this book,
so prices come from the broker statement through `private/prices.csv` instead
of an API. The file is deliberately its own CSV rather than extra columns on
positions.csv: prices change on their own cadence, and in the GitHub Actions
deployment that means refreshing one small secret instead of re-uploading the
whole positions file.

Quotes are clean prices per 100 face, the same convention as `buy_price` in
positions.csv, so the two are directly comparable.
"""
from __future__ import annotations

import csv
from datetime import date as Date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ..models import PricePoint

REQUIRED_COLUMNS = {"isin_or_code", "price"}
_DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d")


def _parse_as_of(raw: str, row_n: int, exceptions: list[str]) -> Date | None:
    for fmt in _DATE_FORMATS:
        # strptime accepts unpadded month/day fields, so a compact value
        # like 2026111 is ambiguous. Only YYYYMMDD has fixed boundaries.
        if fmt == "%Y%m%d" and len(raw) != 8:
            continue
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    exceptions.append(f"prices row {row_n}: bad as_of '{raw}'")
    return None


def load_prices(
    path: Path, *, today: Date | None = None
) -> tuple[dict[str, PricePoint] | None, list[str]]:
    """Read prices.csv into an ISIN-keyed quote map.

    Returns (None, [reason]) when the file is absent or unusable, which the
    formatter renders as a data gap rather than as "no change". Rows with a
    blank price are skipped silently on purpose: seeding the file with every
    ISIN and filling the numbers in later is the expected workflow. When
    ``today`` is provided, a future ``as_of`` is treated like any other bad
    optional date: the price remains usable, but its date is dropped.
    """
    if not path.exists():
        return None, []

    try:
        with path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            fieldnames = list(reader.fieldnames or [])
            duplicates = sorted({
                name for name in fieldnames if fieldnames.count(name) > 1
            })
            if duplicates:
                return None, [f"prices: duplicate columns {duplicates}"]
            missing = REQUIRED_COLUMNS - set(fieldnames)
            if missing:
                return None, [f"prices: missing columns {sorted(missing)}"]
            # DictReader skips blank lines and can consume quoted multiline
            # fields. Keep each record's ending file line for diagnostics.
            rows = [(reader.line_num, row) for row in reader]
    except (OSError, UnicodeError, csv.Error) as e:
        return None, [f"prices: read error: {e}"]

    has_as_of = "as_of" in fieldnames
    out: dict[str, PricePoint] = {}
    exceptions: list[str] = []

    for n, row in rows:
        isin = (row.get("isin_or_code") or "").strip().upper()
        if not isin:
            exceptions.append(f"prices row {n}: missing isin_or_code")
            continue

        raw_price = (row.get("price") or "").strip()
        if not raw_price:
            continue
        try:
            price = Decimal(raw_price)
        except (InvalidOperation, ValueError):
            exceptions.append(f"prices row {n}: bad price '{raw_price}'")
            continue
        if not price.is_finite() or price <= 0:
            exceptions.append(f"prices row {n}: non-positive price '{raw_price}'")
            continue

        as_of: Date | None = None
        raw_as_of = (row.get("as_of") or "").strip() if has_as_of else ""
        if raw_as_of:
            as_of = _parse_as_of(raw_as_of, n, exceptions)
            if as_of is not None and today is not None and as_of > today:
                exceptions.append(
                    f"prices row {n}: as_of {as_of.isoformat()} is after "
                    f"digest date {today.isoformat()}"
                )
                as_of = None

        # Last row normally wins, so appending a fresh quote does what it looks
        # like it does. When both rows are dated, however, do not let an older
        # row pasted at the bottom replace a demonstrably newer quote.
        if isin in out:
            previous = out[isin]
            if previous.as_of is not None and as_of is None:
                exceptions.append(
                    f"prices: duplicate {isin} "
                    f"(keeping dated {previous.as_of.isoformat()} over undated row)"
                )
                continue
            if (
                previous.as_of is not None
                and as_of is not None
                and as_of < previous.as_of
            ):
                exceptions.append(
                    f"prices: duplicate {isin} "
                    f"(keeping newer {previous.as_of.isoformat()})"
                )
                continue
            exceptions.append(f"prices: duplicate {isin} (using last)")
        out[isin] = PricePoint(price=price, as_of=as_of)

    return out, exceptions


def merge_live_prices(
    stored: dict[str, PricePoint] | None,
    live: dict[str, PricePoint],
) -> tuple[dict[str, PricePoint], list[str]]:
    """Layer live quotes over stored fallbacks without moving backward in time."""
    merged = dict(stored or {})
    exceptions: list[str] = []
    for isin, live_quote in live.items():
        fallback = merged.get(isin)
        if (
            fallback is not None
            and fallback.as_of is not None
            and live_quote.as_of is None
        ):
            exceptions.append(
                f"quotes {isin}: live quote has no date; keeping dated fallback "
                f"{fallback.as_of.isoformat()}"
            )
            continue
        if (
            fallback is not None
            and fallback.as_of is not None
            and live_quote.as_of is not None
            and live_quote.as_of < fallback.as_of
        ):
            exceptions.append(
                f"quotes {isin}: live quote dated {live_quote.as_of.isoformat()} "
                f"is older than fallback {fallback.as_of.isoformat()}; keeping fallback"
            )
            continue
        merged[isin] = live_quote
    return merged, exceptions
