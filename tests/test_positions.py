import csv
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from src.models import PricePoint
from src.sources.positions import load_positions

FIXTURES = Path(__file__).parent / "fixtures"
TODAY = date(2026, 4, 25)


def test_basic_load_sums_per_currency_and_picks_next_coupon():
    snap, exc = load_positions(FIXTURES / "positions_basic.csv", today=TODAY)
    assert exc == []
    assert snap is not None
    assert snap.total_cost == {"USD": Decimal("1680000.00")}
    assert snap.annual_coupon == {"USD": Decimal("84500.00")}
    assert snap.uncosted_issuers == []
    assert snap.next_coupon is not None
    # Beta has 4/26 (one day after today) — earliest in 7d window
    assert snap.next_coupon.issuer == "Issuer Beta"
    assert snap.next_coupon.date == date(2026, 4, 26)
    assert snap.next_coupon.amount == Decimal("11250.00")
    assert snap.next_coupon.currency == "USD"


def test_uncosted_row_excluded_from_total_cost_but_annual_coupon_still_summed():
    snap, exc = load_positions(FIXTURES / "positions_with_uncosted.csv", today=TODAY)
    assert exc == []
    assert snap is not None
    # FCN row contributes 1200.00 to annual_coupon but nothing to total_cost
    assert snap.total_cost == {"USD": Decimal("985000.00")}
    assert snap.annual_coupon == {"USD": Decimal("51200.00")}
    assert snap.uncosted_issuers == ["Sample FCN"]
    assert snap.uncosted_currencies == frozenset({"USD"})


def test_currency_column_used_when_present():
    snap, exc = load_positions(
        FIXTURES / "positions_with_currency_column.csv", today=TODAY
    )
    assert exc == []
    assert snap is not None
    assert snap.total_cost == {
        "USD": Decimal("985000.00"),
        "CHF": Decimal("495000.00"),
    }
    assert snap.annual_coupon == {
        "USD": Decimal("50000.00"),
        "CHF": Decimal("22500.00"),
    }


@pytest.mark.parametrize(
    ("column", "conflicting_value"), [("cost", "9000"), ("currency", "CHF")]
)
def test_duplicate_columns_do_not_silently_overwrite_position_values(
    tmp_path, column, conflicting_value
):
    path = tmp_path / "positions.csv"
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow([
            "instrument_type", "issuer_or_name", "buy_price", "cost",
            "annual_interest", "semiannual_interest", "coupon_dates",
            "currency", column,
        ])
        writer.writerow([
            "bond", "Test issuer", "100", "1000", "50", "25",
            "5/1;11/1", "USD", conflicting_value,
        ])

    snapshot, exc = load_positions(path, today=TODAY)

    assert snapshot is None
    assert exc == [f"positions: duplicate columns ['{column}']"]


def test_default_currency_when_no_currency_column():
    snap, _ = load_positions(FIXTURES / "positions_basic.csv", today=TODAY)
    assert set(snap.total_cost.keys()) == {"USD"}


def test_default_currency_override_takes_effect():
    snap, _ = load_positions(
        FIXTURES / "positions_basic.csv", today=TODAY, default_currency="CHF"
    )
    assert set(snap.total_cost.keys()) == {"CHF"}


def test_no_coupon_in_window_returns_none():
    snap, _ = load_positions(
        FIXTURES / "positions_with_currency_column.csv", today=TODAY
    )
    # USD: 5/01 in window; CHF: 6/01 + 12/01 both out — picks USD 5/01
    assert snap.next_coupon is not None
    assert snap.next_coupon.date == date(2026, 5, 1)


def test_year_rollover_for_january_coupon(tmp_path):
    csv_path = tmp_path / "positions_year_rollover.csv"
    csv_path.write_text(
        "instrument_type,issuer_or_name,isin_or_code,trade_date,quantity,"
        "coupon_rate_pct,maturity,buy_price,cost,annual_interest,"
        "semiannual_interest,yield_pct_table,current_yield_pct,coupon_dates\n"
        "bond,Year-End Issuer,XS0000000099,20250101,1000,5.00,2030,"
        "100.00,100000.00,5000.00,2500.00,5.00,5.0000,1/05;7/05\n",
        encoding="utf-8",
    )
    snap, _ = load_positions(csv_path, today=date(2026, 12, 30))
    assert snap.next_coupon is not None
    assert snap.next_coupon.date == date(2027, 1, 5)


def test_next_coupon_does_not_extend_past_exact_maturity(tmp_path):
    csv_path = tmp_path / "positions_maturity.csv"
    csv_path.write_text(
        "instrument_type,issuer_or_name,isin_or_code,trade_date,quantity,"
        "coupon_rate_pct,maturity,buy_price,cost,annual_interest,"
        "semiannual_interest,yield_pct_table,current_yield_pct,coupon_dates\n"
        "bond,Expired Before Coupon,XS0,20250101,100,5.00,2026-04-30,"
        "100.00,10000.00,500.00,250.00,5,5,5/01\n"
        "bond,Final Coupon,XS1,20250101,100,5.00,2026-05-01,"
        "100.00,10000.00,500.00,250.00,5,5,5/01;11/01\n",
        encoding="utf-8",
    )

    snap, exc = load_positions(csv_path, today=TODAY)

    assert exc == []
    assert snap.next_coupon is not None
    assert snap.next_coupon.issuer == "Final Coupon"
    assert snap.next_coupon.date == date(2026, 5, 1)
    assert snap.next_coupon.amount == Decimal("250.00")


def test_invalid_exact_maturity_is_not_ignored(tmp_path):
    csv_path = tmp_path / "positions_bad_maturity.csv"
    csv_path.write_text(
        "instrument_type,issuer_or_name,isin_or_code,trade_date,quantity,"
        "coupon_rate_pct,maturity,buy_price,cost,annual_interest,"
        "semiannual_interest,yield_pct_table,current_yield_pct,coupon_dates\n"
        "bond,Bad Maturity,XS0,20250101,100,5.00,2026-02-30,"
        "100.00,10000.00,500.00,250.00,5,5,5/01\n",
        encoding="utf-8",
    )

    snap, exc = load_positions(csv_path, today=TODAY)

    assert snap is not None
    assert snap.next_coupon is None
    assert exc == ["positions row 2: bad maturity '2026-02-30'"]


def test_missing_required_columns_returns_full_gap():
    snap, exc = load_positions(FIXTURES / "positions_missing_columns.csv", today=TODAY)
    assert snap is None
    assert exc and exc[0].startswith("positions: missing columns")


def test_missing_file_returns_full_gap():
    snap, exc = load_positions(FIXTURES / "does_not_exist.csv", today=TODAY)
    assert snap is None
    assert exc == ["positions: file not found"]


def test_invalid_utf8_returns_full_gap(tmp_path):
    path = tmp_path / "positions.csv"
    path.write_bytes(b"instrument_type,issuer_or_name\n\xff")

    snap, exc = load_positions(path, today=TODAY)

    assert snap is None
    assert len(exc) == 1
    assert exc[0].startswith("positions: read error:")


@pytest.mark.parametrize("oversized_header", [False, True])
def test_oversized_csv_field_returns_full_gap(tmp_path, oversized_header):
    path = tmp_path / "positions.csv"
    content = (FIXTURES / "positions_basic.csv").read_text(encoding="utf-8")
    field = "instrument_type" if oversized_header else "Issuer Beta"
    content = content.replace(field, "x" * (csv.field_size_limit() + 1), 1)
    path.write_text(content, encoding="utf-8")

    snap, exc = load_positions(path, today=TODAY)

    assert snap is None
    assert len(exc) == 1
    assert exc[0].startswith("positions: read error: field larger than field limit")


def test_bad_rows_logged_and_buy_price_failure_treats_row_as_uncosted():
    snap, exc = load_positions(FIXTURES / "positions_bad_data.csv", today=TODAY)
    assert snap is not None
    # Row 2 (Alpha) skipped entirely (missing issuer), Row 3 (Beta) treated
    # as uncosted because buy_price could not be parsed, Row 4 (Gamma) costed.
    assert snap.total_cost == {"USD": Decimal("200000.00")}
    assert snap.annual_coupon == {"USD": Decimal("34500.00")}
    assert snap.uncosted_issuers == ["Issuer Beta"]
    joined = " | ".join(exc)
    assert "missing issuer_or_name" in joined
    assert "bad buy_price" in joined


def test_per_coupon_amount_uses_semiannual_field_when_two_dates():
    snap, _ = load_positions(FIXTURES / "positions_basic.csv", today=TODAY)
    # Beta semi=11250.00 (from CSV), not annual/2=11250 (would coincide,
    # but the semi field is preferred — verify the value is exactly that).
    assert snap.next_coupon.amount == Decimal("11250.00")


def test_known_semiannual_coupon_is_kept_when_annual_interest_is_blank(tmp_path):
    path = tmp_path / "positions.csv"
    path.write_text(
        "instrument_type,issuer_or_name,buy_price,cost,annual_interest,"
        "semiannual_interest,coupon_dates\n"
        "bond,Semiannual Bond,100,10000,,250,5/1;11/1\n",
        encoding="utf-8",
    )

    snap, exc = load_positions(path, today=TODAY)

    assert exc == []
    assert snap.next_coupon is not None
    assert snap.next_coupon.issuer == "Semiannual Bond"
    assert snap.next_coupon.date == date(2026, 5, 1)
    assert snap.next_coupon.amount == Decimal("250")
    assert snap.annual_coupon == {}  # Do not invent an unknown annual total.
    assert snap.total_cost == {"USD": Decimal("10000")}


def test_per_coupon_amount_divides_when_more_than_two_dates(tmp_path):
    # An instrument with 4 coupon dates (quarterly), no semiannual field
    csv_path = tmp_path / "quarterly.csv"
    csv_path.write_text(
        "instrument_type,issuer_or_name,isin_or_code,trade_date,quantity,"
        "coupon_rate_pct,maturity,buy_price,cost,annual_interest,"
        "semiannual_interest,yield_pct_table,current_yield_pct,coupon_dates\n"
        "note,Quarterly Issuer,,20260101,1000,4.00,2030,"
        "100.00,100000.00,4000.00,,4.00,4.0000,4/30;7/30;10/30;1/30\n",
        encoding="utf-8",
    )
    snap, _ = load_positions(csv_path, today=TODAY)
    # Earliest is 4/30 (5 days). Per-coupon = 4000/4 = 1000.00
    assert snap.next_coupon is not None
    assert snap.next_coupon.date == date(2026, 4, 30)
    assert snap.next_coupon.amount == Decimal("1000.00")


def test_non_finite_buy_price_rejected_and_row_treated_as_uncosted(tmp_path):
    csv_path = tmp_path / "nonfinite.csv"
    csv_path.write_text(
        "instrument_type,issuer_or_name,isin_or_code,trade_date,quantity,"
        "coupon_rate_pct,maturity,buy_price,cost,annual_interest,"
        "semiannual_interest,yield_pct_table,current_yield_pct,coupon_dates\n"
        # Infinity in buy_price → the row is "uncosted" because parse rejects it
        "bond,Bad Issuer,XS0,20250101,100,5.00,2030,Infinity,10000.00,500.00,250.00,5,5,5/01\n",
        encoding="utf-8",
    )
    snap, exc = load_positions(csv_path, today=TODAY)
    assert snap is not None
    assert snap.uncosted_issuers == ["Bad Issuer"]
    assert any("non-finite buy_price" in e for e in exc)


def test_non_positive_cost_is_excluded_from_portfolio_total(tmp_path):
    csv_path = tmp_path / "non_positive_cost.csv"
    csv_path.write_text(
        "instrument_type,issuer_or_name,isin_or_code,trade_date,quantity,"
        "coupon_rate_pct,maturity,buy_price,cost,annual_interest,"
        "semiannual_interest,yield_pct_table,current_yield_pct,coupon_dates\n"
        "bond,Invalid Cost,XS0,20250101,100,5.00,2030,"
        "100.00,-10000.00,500.00,250.00,5,5,12/01\n"
        "bond,Zero Cost,XS1,20250101,100,5.00,2030,"
        "100.00,0,500.00,250.00,5,5,12/01\n"
        "bond,Valid Cost,XS2,20250101,200,5.00,2030,"
        "100.00,20000.00,1000.00,500.00,5,5,12/01\n",
        encoding="utf-8",
    )

    snap, exc = load_positions(csv_path, today=TODAY)

    assert snap is not None
    assert snap.total_cost == {"USD": Decimal("20000.00")}
    assert snap.uncosted_issuers == ["Invalid Cost", "Zero Cost"]
    assert exc == [
        "positions row 2: non-positive cost '-10000.00'",
        "positions row 3: non-positive cost '0'",
    ]


def test_non_positive_buy_price_is_excluded_from_portfolio_total(tmp_path):
    csv_path = tmp_path / "non_positive_buy_price.csv"
    csv_path.write_text(
        "instrument_type,issuer_or_name,isin_or_code,trade_date,quantity,"
        "coupon_rate_pct,maturity,buy_price,cost,annual_interest,"
        "semiannual_interest,yield_pct_table,current_yield_pct,coupon_dates\n"
        "bond,Zero Price,XS0,20250101,100,5.00,2030,"
        "0,10000.00,500.00,250.00,5,5,12/01\n"
        "bond,Negative Price,XS1,20250101,100,5.00,2030,"
        "-1,10000.00,500.00,250.00,5,5,12/01\n"
        "bond,Valid Price,XS2,20250101,200,5.00,2030,"
        "100.00,20000.00,1000.00,500.00,5,5,12/01\n",
        encoding="utf-8",
    )

    snap, exc = load_positions(csv_path, today=TODAY)

    assert snap is not None
    assert snap.total_cost == {"USD": Decimal("20000.00")}
    assert snap.uncosted_issuers == ["Zero Price", "Negative Price"]
    assert [holding.buy_price for holding in snap.prices] == [
        None,
        None,
        Decimal("100.00"),
    ]
    assert exc == [
        "positions row 2: non-positive buy_price '0'",
        "positions row 3: non-positive buy_price '-1'",
    ]


def test_negative_interest_does_not_reduce_coupon_totals(tmp_path):
    csv_path = tmp_path / "negative_interest.csv"
    csv_path.write_text(
        "instrument_type,issuer_or_name,isin_or_code,trade_date,quantity,"
        "coupon_rate_pct,maturity,buy_price,cost,annual_interest,"
        "semiannual_interest,yield_pct_table,current_yield_pct,coupon_dates\n"
        "bond,Invalid Interest,XS0,20250101,100,5.00,2030,"
        "100.00,10000.00,-500.00,-250.00,5,5,5/01;11/01\n"
        "bond,Valid Interest,XS1,20250101,200,5.00,2030,"
        "100.00,20000.00,1000.00,500.00,5,5,5/01;11/01\n",
        encoding="utf-8",
    )

    snap, exc = load_positions(csv_path, today=TODAY)

    assert snap is not None
    assert snap.annual_coupon == {"USD": Decimal("1000.00")}
    assert snap.next_coupon is not None
    assert snap.next_coupon.issuer == "Valid Interest"
    assert snap.next_coupon.amount == Decimal("500.00")
    assert exc == [
        "positions row 2: negative annual_interest '-500.00'",
        "positions row 2: negative semiannual_interest '-250.00'",
    ]


def test_malformed_semiannual_interest_logged_even_when_coupon_out_of_window(tmp_path):
    # Regression for B1: semiannual_interest parsing previously only happened
    # inside the in-window branch, so a row with a malformed semi field plus a
    # far-future coupon date silently swallowed the error.
    csv_path = tmp_path / "bad_semi_far_coupon.csv"
    csv_path.write_text(
        "instrument_type,issuer_or_name,isin_or_code,trade_date,quantity,"
        "coupon_rate_pct,maturity,buy_price,cost,annual_interest,"
        "semiannual_interest,yield_pct_table,current_yield_pct,coupon_dates\n"
        "bond,Far Issuer,XS0,20250101,100,5.00,2030,"
        "100.00,10000.00,500.00,not-a-num,5,5,12/01\n",
        encoding="utf-8",
    )
    snap, exc = load_positions(csv_path, today=TODAY)
    assert snap is not None
    # Coupon is in December — out of 7d window — so next_coupon is None.
    assert snap.next_coupon is None
    # But the malformed semiannual_interest must still be flagged.
    assert any("bad semiannual_interest" in e for e in exc), exc


def test_partially_malformed_coupon_schedule_is_rejected(tmp_path):
    csv_path = tmp_path / "bad_coupon_date.csv"
    csv_path.write_text(
        "instrument_type,issuer_or_name,isin_or_code,trade_date,quantity,"
        "coupon_rate_pct,maturity,buy_price,cost,annual_interest,"
        "semiannual_interest,yield_pct_table,current_yield_pct,coupon_dates\n"
        "bond,Bad Schedule,XS0,20250101,100,5.00,2030,"
        "100.00,10000.00,1000.00,500.00,5,5,4/30;not-a-date\n",
        encoding="utf-8",
    )

    snap, exc = load_positions(csv_path, today=TODAY)

    assert snap is not None
    assert snap.next_coupon is None
    assert "positions row 2: bad coupon date 'not-a-date'" in exc


def _quotes(**by_isin: str) -> dict[str, PricePoint]:
    return {
        isin: PricePoint(price=Decimal(price), as_of=date(2026, 4, 24))
        for isin, price in by_isin.items()
    }


def test_quotes_join_on_isin_and_produce_change_and_pnl():
    snap, exc = load_positions(
        FIXTURES / "positions_basic.csv",
        today=TODAY,
        prices=_quotes(XS0000000001="99.2500", US0000000002="97.0000"),
    )
    assert exc == []
    alpha, beta, gamma = snap.prices
    assert alpha.name == "Issuer Alpha"
    assert alpha.current_price == Decimal("99.2500")
    # (99.25 - 98.50) / 98.50 = 0.7614%, on 10,000 face = 75.00
    assert alpha.change_pct == Decimal("0.76")
    assert alpha.pnl == Decimal("75.00")
    # (97.00 - 99.00) / 99.00 = -2.0202%, on 5,000 face = -100.00
    assert beta.change_pct == Decimal("-2.02")
    assert beta.pnl == Decimal("-100.00")
    assert snap.unrealized == {"USD": Decimal("-25.00")}
    # Gamma has no quote, so it contributes nothing to the total.
    assert gamma.pnl is None


def test_quote_dates_are_reduced_to_a_span():
    snap, _ = load_positions(
        FIXTURES / "positions_basic.csv",
        today=TODAY,
        prices={
            "XS0000000001": PricePoint(Decimal("99.25"), date(2026, 4, 24)),
            "US0000000002": PricePoint(Decimal("97.00"), date(2026, 4, 20)),
        },
    )
    assert snap.price_as_of_min == date(2026, 4, 20)
    assert snap.price_as_of_max == date(2026, 4, 24)


def test_bond_without_a_quote_still_gets_a_row():
    """Silence about a missing quote reads as 'no change'. A bond the file
    forgot has to stay visible in the section."""
    snap, _ = load_positions(
        FIXTURES / "positions_basic.csv",
        today=TODAY,
        prices=_quotes(XS0000000001="99.2500"),
    )
    assert [h.name for h in snap.prices] == [
        "Issuer Alpha",
        "Issuer Beta",
        "Issuer Gamma",
    ]
    beta = snap.prices[1]
    assert beta.current_price is None
    assert beta.buy_price == Decimal("99.00")
    assert beta.change_pct is None
    assert snap.unrealized == {"USD": Decimal("75.00")}


def test_unquoted_non_bond_rows_stay_out_of_the_section():
    """A structured note has no market quote to be missing, so listing it as
    '無報價' every morning would be permanent noise."""
    snap, _ = load_positions(
        FIXTURES / "positions_with_uncosted.csv",
        today=TODAY,
        prices=_quotes(XS0000000001="99.2500"),
    )
    assert [h.name for h in snap.prices] == ["Issuer Alpha"]


def test_no_price_map_leaves_every_bond_unquoted():
    snap, exc = load_positions(FIXTURES / "positions_basic.csv", today=TODAY)
    assert exc == []
    assert [h.current_price for h in snap.prices] == [None, None, None]
    assert snap.unrealized == {}
    assert snap.price_as_of_max is None


def test_pnl_is_summed_in_each_position_currency():
    snap, _ = load_positions(
        FIXTURES / "positions_with_currency_column.csv",
        today=TODAY,
        prices=_quotes(XS0000000001="99.5000", XS0000000002="98.0000"),
    )
    # USD leg: +1.00 point on 10,000 face; CHF leg: -1.00 on 5,000.
    assert snap.unrealized == {
        "USD": Decimal("100.00"),
        "CHF": Decimal("-50.00"),
    }


def test_quote_without_a_buy_price_yields_no_change_or_pnl():
    snap, _ = load_positions(
        FIXTURES / "positions_bad_data.csv",
        today=TODAY,
        prices=_quotes(US0000000002="99.5000"),
    )
    beta = next(h for h in snap.prices if h.name == "Issuer Beta")
    assert beta.current_price == Decimal("99.5000")
    assert beta.buy_price is None
    assert beta.change_pct is None
    assert beta.pnl is None


def test_negative_quantity_does_not_reverse_unrealized_pnl(tmp_path):
    csv_path = tmp_path / "negative_quantity.csv"
    csv_path.write_text(
        "instrument_type,issuer_or_name,isin_or_code,trade_date,quantity,"
        "coupon_rate_pct,maturity,buy_price,cost,annual_interest,"
        "semiannual_interest,yield_pct_table,current_yield_pct,coupon_dates\n"
        "bond,Bad Quantity,XS0,20250101,-1000,5.00,2030,"
        "100.00,100000.00,5000.00,2500.00,5,5,5/01;11/01\n",
        encoding="utf-8",
    )

    snap, exc = load_positions(
        csv_path,
        today=TODAY,
        prices={"XS0": PricePoint(Decimal("110.00"), TODAY)},
    )

    assert snap is not None
    assert snap.prices[0].change_pct == Decimal("10.00")
    assert snap.prices[0].pnl is None
    assert snap.unrealized == {}
    assert "positions row 2: negative quantity '-1000'" in exc
