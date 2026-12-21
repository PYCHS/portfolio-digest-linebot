import os
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import src.main as main_module
from src.dedup import load_seen, normalize
from src.line_client import LINE_MESSAGE_LIMIT, LINE_TEXT_LIMIT
from src.main import main
from src.models import PricePoint

TPE = ZoneInfo("Asia/Taipei")
NOW = datetime(2026, 4, 25, 12, 0, 0, tzinfo=TPE)


def _write_files(tmp_path: Path) -> dict[str, Path]:
    ledger = tmp_path / "ledger.csv"
    ledger.write_text(
        "date,amount,currency,category,description\n"
        "2026-04-01,1000.00,USD,deposit,April funding\n"
        "2026-04-25,55.00,USD,coupon,Coupon today\n",
        encoding="utf-8",
    )
    positions = tmp_path / "positions.csv"
    positions.write_text(
        "instrument_type,issuer_or_name,isin_or_code,trade_date,quantity,"
        "coupon_rate_pct,maturity,buy_price,cost,annual_interest,"
        "semiannual_interest,yield_pct_table,current_yield_pct,coupon_dates\n"
        "bond,Issuer Alpha,XS0000000001,20250101,10000,5.00,2030,"
        "98.50,985000.00,50000.00,25000.00,5.20,5.0761,11/01;5/01\n",
        encoding="utf-8",
    )
    watchlist = tmp_path / "watchlist.yaml"
    watchlist.write_text(
        "issuers:\n"
        "  - id: ACME\n"
        "    name: ACME Holdings AG\n"
        "    rss:\n"
        "      - https://example.com/acme.rss\n"
        "    enabled: true\n"
        "settings:\n"
        "  lookback_hours: 24\n"
        "  max_items_per_issuer: 1\n"
        "  dedup_lookback_days: 3\n"
        "  similarity_threshold: 0.85\n"
        "  alert_keywords: []\n",
        encoding="utf-8",
    )
    seen = tmp_path / "seen.json"
    return {"ledger": ledger, "positions": positions, "watchlist": watchlist, "seen": seen}


def _setup_env(monkeypatch, paths: dict[str, Path]) -> None:
    monkeypatch.setenv("LEDGER_PATH", str(paths["ledger"]))
    monkeypatch.setenv("POSITIONS_PATH", str(paths["positions"]))
    monkeypatch.setenv("WATCHLIST_PATH", str(paths["watchlist"]))
    monkeypatch.setenv("NEWS_SEEN_PATH", str(paths["seen"]))
    # Optional inputs must also stay inside the fixture directory; otherwise
    # inherited environment settings or .env can expose developer data here.
    fixture_dir = paths["seen"].parent
    monkeypatch.setenv("PRICES_PATH", str(fixture_dir / "prices.csv"))
    monkeypatch.setenv("RECURRING_PATH", str(fixture_dir / "recurring.csv"))
    monkeypatch.setenv("LLM_CONTEXT_PATH", str(fixture_dir / "llm_context.txt"))
    monkeypatch.setenv("TIMEZONE", "Asia/Taipei")
    # Scraping live quote sources is not what these CLI tests exercise;
    # the collector has its own suite. Individual tests re-enable it.
    monkeypatch.setenv("FETCH_QUOTES", "0")
    monkeypatch.setattr(main_module, "_now_in_tz", lambda _tz: NOW)


def _setup_http(requests_mock) -> None:
    requests_mock.get(
        "https://api.frankfurter.app/latest",
        json={"date": "2026-04-25", "rates": {"CHF": 0.9123}},
    )
    requests_mock.get(
        "https://api.frankfurter.app/2026-04-24",
        json={"date": "2026-04-24", "rates": {"CHF": 0.9134}},
    )
    requests_mock.get(
        "https://open.er-api.com/v6/latest/USD",
        json={"rates": {"TWD": 31.8477}},
    )
    requests_mock.get(
        "https://example.com/acme.rss",
        text=(
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<rss version=\"2.0\"><channel>"
            "<title>ACME Press</title>"
            "<item>"
            "<title>ACME Q1 results in line with guidance</title>"
            "<link>https://acme.com/q1</link>"
            "<pubDate>Sat, 25 Apr 2026 02:00:00 +0000</pubDate>"
            "</item>"
            "</channel></rss>"
        ),
    )


def test_dry_run_renders_message_with_data_from_all_sources(
    tmp_path, monkeypatch, requests_mock, capsys
):
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)

    rc = main(["--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out

    assert out.startswith("【每日投資摘要】2026-04-25（台北時間）")
    assert "✅ 狀態：一切正常" in out
    # News from RSS (no LLM key in this test → bare headlines, no source/link)
    assert "ACME: ACME Q1 results in line with guidance" in out
    # FX (rates rounded to 4dp; DoD = (0.9123 - 0.9134) / 0.9134 * 100 = -0.12)
    assert "USD/CHF: 0.9123（較前日 -0.12%）" in out
    assert "CHF/USD: 1.0961" in out
    # FX now leads the data sections, ahead of news.
    assert out.index("💱 匯率") < out.index("📰 新聞")
    # Snapshot
    assert "總成本：985,000.00 USD" in out
    assert "預估年息：50,000.00 USD" in out
    # Cashflow: today=55.00 USD, MTD=1055.00 USD, both 0 CHF
    assert "今日：+55.00 USD | +0.00 CHF" in out
    assert "本月累計：+1,055.00 USD | +0.00 CHF" in out
    assert "餘額：USD 1,055.00 | CHF 0.00" in out


@pytest.mark.parametrize(
    ("collector", "field", "source"),
    [
        ("fetch_news", "news", "news"),
        ("fetch_fx", "fx", "fx"),
        ("load_ledger", "cashflow", "ledger"),
        ("load_positions", "snapshot", "positions"),
        ("project_cashflows", "projected", "schedule"),
    ],
)
def test_collector_exception_preserves_other_digest_sections(
    tmp_path, monkeypatch, requests_mock, collector, field, source
):
    paths = _write_files(tmp_path)
    _setup_http(requests_mock)
    kwargs = dict(
        now=NOW,
        watchlist_path=paths["watchlist"],
        seen_path=paths["seen"],
        ledger_path=paths["ledger"],
        positions_path=paths["positions"],
        prices_path=tmp_path / "prices.csv",
        recurring_path=tmp_path / "recurring.csv",
        fetch_live_quotes=False,
        persist_seen=False,
    )
    baseline = main_module.build_digest(**kwargs)
    fields = ("news", "fx", "cashflow", "snapshot", "projected", "greeting")
    assert all(getattr(baseline, name) is not None for name in fields)

    def fail_collector(*_args, **_kwargs):
        raise RuntimeError("simulated collector failure")

    monkeypatch.setattr(main_module, collector, fail_collector)
    digest = main_module.build_digest(**kwargs)

    assert getattr(digest, field) is None
    for name in fields:
        if name != field:
            assert getattr(digest, name) == getattr(baseline, name)
    assert digest.exceptions == baseline.exceptions + [
        f"{source}: unexpected RuntimeError"
    ]
    assert not paths["seen"].exists()


@pytest.mark.parametrize("variable", ["PRICES_PATH", "RECURRING_PATH", "LLM_CONTEXT_PATH"])
def test_cli_fixture_does_not_read_inherited_optional_files(
    tmp_path, monkeypatch, requests_mock, capsys, variable
):
    paths = _write_files(tmp_path)
    inherited = tmp_path / "developer-owned-input.txt"
    inherited.write_text("not test fixture data", encoding="utf-8")
    monkeypatch.setenv(variable, str(inherited))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    original_open = Path.open

    def guarded_open(self, *args, **kwargs):
        if self == inherited:
            pytest.fail(f"CLI test read inherited {variable}")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)

    assert main(["--dry-run"]) == 0
    assert "每日投資摘要" in capsys.readouterr().out


def test_default_run_renders_to_stdout_without_pushing(
    tmp_path, monkeypatch, requests_mock, capsys
):
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    # Make absolutely sure no env-driven push is attempted
    monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("LINE_GROUP_ID", raising=False)

    rc = main([])
    assert rc == 0
    out = capsys.readouterr().out
    assert "每日投資摘要" in out
    # No POST to LINE was made
    assert not any("line.me" in r.url for r in requests_mock.request_history)


def test_direct_cli_loads_dotenv_from_working_directory(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    (tmp_path / ".env").write_text("LOG_LEVEL=not-a-level\n", encoding="utf-8")

    try:
        rc = main(["--dry-run"])
    finally:
        # python-dotenv writes directly to os.environ, outside monkeypatch's
        # bookkeeping, so keep this test isolated from the rest of the suite.
        os.environ.pop("LOG_LEVEL", None)

    assert rc == 2
    assert "invalid LOG_LEVEL" in capsys.readouterr().err


def test_invalid_dotenv_encoding_stops_before_collecting(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    (tmp_path / ".env").write_bytes(b"LOG_LEVEL=\xff\n")
    monkeypatch.setattr(
        main_module, "build_digest", lambda **kwargs: pytest.fail("started collectors")
    )

    assert main(["--dry-run"]) == 2
    assert capsys.readouterr().err == "error: cannot read .env (UnicodeDecodeError)\n"


def test_help_is_available_with_invalid_dotenv_encoding(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    (tmp_path / ".env").write_bytes(b"LOG_LEVEL=\xff\n")
    monkeypatch.setattr(
        main_module, "build_digest", lambda **kwargs: pytest.fail("started collectors")
    )

    with pytest.raises(SystemExit) as exit_info:
        main(["--help"])

    assert exit_info.value.code == 0
    captured = capsys.readouterr()
    assert "usage: portfolio-digest" in captured.out
    assert "--dry-run" in captured.out
    assert "--push" in captured.out
    assert captured.err == ""


def test_push_flag_sends_rendered_message_to_line_group(
    tmp_path, monkeypatch, requests_mock, capsys
):
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "test-token")
    monkeypatch.setenv("LINE_GROUP_ID", "C-test-group")
    requests_mock.post("https://api.line.me/v2/bot/message/push", status_code=200, json={})

    rc = main(["--push"])
    assert rc == 0

    push_reqs = [r for r in requests_mock.request_history if "line.me" in r.url]
    assert len(push_reqs) == 1
    body = push_reqs[0].json()
    assert body["to"] == "C-test-group"
    assert body["messages"][0]["type"] == "text"
    assert "每日投資摘要" in body["messages"][0]["text"]
    assert push_reqs[0].headers["Authorization"] == "Bearer test-token"

    out = capsys.readouterr().out
    assert "(pushed to LINE)" in out


def test_push_strips_surrounding_credential_whitespace(
    tmp_path, monkeypatch, requests_mock
):
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "  test-token\n")
    monkeypatch.setenv("LINE_GROUP_ID", "\tC-test-group ")
    requests_mock.post("https://api.line.me/v2/bot/message/push", status_code=200, json={})

    rc = main(["--push"])

    assert rc == 0
    push_req = next(r for r in requests_mock.request_history if "line.me" in r.url)
    assert push_req.headers["Authorization"] == "Bearer test-token"
    assert push_req.json()["to"] == "C-test-group"


def test_push_without_required_env_returns_rc2(
    tmp_path, monkeypatch, requests_mock, capsys
):
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("LINE_GROUP_ID", raising=False)

    rc = main(["--push"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "LINE_CHANNEL_ACCESS_TOKEN" in err
    # Invalid push configuration must fail before collectors run or dedup
    # state is consumed; otherwise the next valid push can lose headlines.
    assert requests_mock.request_history == []
    assert not paths["seen"].exists()


@pytest.mark.parametrize(
    ("token", "group_id"),
    [("   ", "C-test-group"), ("test-token", "\t  ")],
)
def test_push_with_blank_credentials_fails_before_collecting(
    tmp_path, monkeypatch, requests_mock, capsys, token, group_id
):
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", token)
    monkeypatch.setenv("LINE_GROUP_ID", group_id)

    rc = main(["--push"])

    assert rc == 2
    assert "LINE_CHANNEL_ACCESS_TOKEN" in capsys.readouterr().err
    assert requests_mock.request_history == []
    assert not paths["seen"].exists()


def test_push_failure_returns_rc3(
    tmp_path, monkeypatch, requests_mock, capsys
):
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "test-token")
    monkeypatch.setenv("LINE_GROUP_ID", "C-test-group")
    original_seen = (
        '{"entries": [{"title_norm": "older headline", '
        '"first_seen": "2026-04-25T09:00:00+08:00"}]}\n'
    )
    paths["seen"].write_text(original_seen, encoding="utf-8")
    requests_mock.post(
        "https://api.line.me/v2/bot/message/push",
        status_code=401,
        json={"message": "Authentication failed"},
    )

    rc = main(["--push"])
    assert rc == 3
    err = capsys.readouterr().err
    assert "LINE push failed" in err
    assert "401" in err
    assert paths["seen"].read_text(encoding="utf-8") == original_seen


def test_first_push_failure_keeps_news_available_for_retry(
    tmp_path, monkeypatch, requests_mock, capsys
):
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "test-token")
    monkeypatch.setenv("LINE_GROUP_ID", "C-test-group")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    push_url = "https://api.line.me/v2/bot/message/push"
    requests_mock.post(
        push_url,
        [
            {"status_code": 401, "json": {"message": "Authentication failed"}},
            {"status_code": 200, "json": {}},
        ],
    )
    assert not paths["seen"].exists()

    assert main(["--push"]) == 3
    assert "LINE push failed" in capsys.readouterr().err
    assert not paths["seen"].exists()

    assert main(["--push"]) == 0
    headline = "ACME Q1 results in line with guidance"
    pushes = [r for r in requests_mock.request_history if r.url == push_url]
    assert len(pushes) == 2
    for request in pushes:
        assert headline in "".join(m["text"] for m in request.json()["messages"])
    assert [entry.title_norm for entry in load_seen(paths["seen"])] == [
        normalize(headline)
    ]


@pytest.mark.parametrize("existing_seen", [False, True])
def test_oversized_digest_restores_seen_state_without_calling_line(
    tmp_path, monkeypatch, requests_mock, capsys, existing_seen
):
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "synthetic-token")
    monkeypatch.setenv("LINE_GROUP_ID", "C-synthetic-group")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    original_seen = (
        b'{"entries": [{"title_norm": "older headline", '
        b'"first_seen": "2026-04-25T09:00:00+08:00"}]}\n'
    )
    if existing_seen:
        paths["seen"].write_bytes(original_seen)

    recorded_before_delivery = []

    def oversized_render(_digest):
        # Confirm collection really advanced dedup state before exercising
        # the real LINE client's local size check (not a mocked failure).
        recorded_before_delivery.extend(load_seen(paths["seen"]))
        return "x" * (LINE_TEXT_LIMIT * LINE_MESSAGE_LIMIT + 1)

    monkeypatch.setattr(main_module, "render", oversized_render)

    assert main(["--push"]) == 3

    captured = capsys.readouterr()
    assert "message too long" in captured.err
    assert captured.out == ""
    assert normalize("ACME Q1 results in line with guidance") in {
        entry.title_norm for entry in recorded_before_delivery
    }
    if existing_seen:
        assert paths["seen"].read_bytes() == original_seen
    else:
        assert not paths["seen"].exists()
    assert not any("line.me" in r.url for r in requests_mock.request_history)


def test_restore_does_not_reuse_another_runs_temp_file(tmp_path):
    seen = tmp_path / "seen.json"
    seen.write_text("new state", encoding="utf-8")
    other_run_temp = tmp_path / ".seen.json.rollback.tmp"
    other_run_temp.write_text("restore in progress", encoding="utf-8")

    main_module._restore_file(
        seen,
        existed=True,
        content=b"original state",
    )

    assert seen.read_bytes() == b"original state"
    assert other_run_temp.read_text(encoding="utf-8") == "restore in progress"
    assert list(tmp_path.glob(".seen.json.*.rollback.tmp")) == []


def test_push_and_dry_run_are_mutually_exclusive(capsys):
    with pytest.raises(SystemExit):
        main(["--push", "--dry-run"])
    err = capsys.readouterr().err
    assert "not allowed with" in err.lower()


def test_invalid_timezone_returns_rc2_without_traceback(monkeypatch, capsys):
    monkeypatch.setenv("TIMEZONE", "Not/A_Real_Timezone")

    rc = main(["--dry-run"])

    assert rc == 2
    err = capsys.readouterr().err
    assert "invalid TIMEZONE" in err
    assert "Not/A_Real_Timezone" in err


def test_non_normalized_timezone_returns_rc2_without_traceback(monkeypatch, capsys):
    monkeypatch.setenv("TIMEZONE", "../Asia/Taipei")

    rc = main(["--dry-run"])

    assert rc == 2
    err = capsys.readouterr().err
    assert "invalid TIMEZONE" in err
    assert "../Asia/Taipei" in err


def test_invalid_log_level_returns_rc2_without_traceback(monkeypatch, capsys):
    monkeypatch.setenv("LOG_LEVEL", "verbose")

    rc = main(["--dry-run"])

    assert rc == 2
    err = capsys.readouterr().err
    assert "invalid LOG_LEVEL" in err
    assert "VERBOSE" in err


def test_invalid_utf8_llm_context_falls_back_without_crashing(
    tmp_path, monkeypatch, requests_mock, capsys
):
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    context = tmp_path / "llm_context.txt"
    context.write_bytes(b"\xff\xfe")
    monkeypatch.setenv("LLM_CONTEXT_PATH", str(context))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    rc = main(["--dry-run"])

    assert rc == 0
    assert "每日投資摘要" in capsys.readouterr().out


def test_llm_api_key_whitespace_is_stripped_before_use(
    tmp_path, monkeypatch, requests_mock, capsys
):
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "  test-llm-key\n")
    observed_keys = []

    def fake_greeting(today, *, api_key, model):
        observed_keys.append(api_key)
        return "早安\n今日名言\n今日笑話", []

    def fake_analysis(news, *, api_key, model, context):
        observed_keys.append(api_key)
        return news, None, []

    monkeypatch.setattr(main_module, "generate_greeting", fake_greeting)
    monkeypatch.setattr(main_module, "analyze_news", fake_analysis)

    assert main(["--dry-run"]) == 0
    assert observed_keys == ["test-llm-key", "test-llm-key"]
    assert "每日投資摘要" in capsys.readouterr().out


@pytest.mark.parametrize("value", ["0", "-1"])
def test_non_positive_projection_days_returns_rc2(monkeypatch, capsys, value):
    monkeypatch.setenv("PROJECTION_DAYS", value)

    rc = main(["--dry-run"])

    assert rc == 2
    err = capsys.readouterr().err
    assert "invalid PROJECTION_DAYS" in err
    assert "positive integer" in err


def test_projection_days_beyond_calendar_range_fails_before_collecting(
    monkeypatch, capsys
):
    monkeypatch.setattr(main_module, "_now_in_tz", lambda _tz: NOW)
    monkeypatch.setenv("PROJECTION_DAYS", str((date.max - NOW.date()).days + 1))
    monkeypatch.setattr(
        main_module, "build_digest", lambda **kwargs: pytest.fail("started collectors")
    )

    assert main(["--dry-run"]) == 2
    assert "PROJECTION_DAYS" in capsys.readouterr().err


def test_dry_run_does_not_write_news_seen_file(
    tmp_path, monkeypatch, requests_mock, capsys
):
    """Dry-run is a preview — it must not consume dedup state. Otherwise
    running --dry-run before --push surfaces different items in each."""
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    assert not paths["seen"].exists()

    rc = main(["--dry-run"])
    assert rc == 0
    assert not paths["seen"].exists(), "--dry-run wrote seen.json"


def test_push_writes_news_seen_file(
    tmp_path, monkeypatch, requests_mock, capsys
):
    """--push commits dedup state so tomorrow's run doesn't re-send the same
    headlines."""
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    monkeypatch.setenv("LINE_CHANNEL_ACCESS_TOKEN", "test-token")
    monkeypatch.setenv("LINE_GROUP_ID", "C-test-group")
    requests_mock.post("https://api.line.me/v2/bot/message/push", status_code=200, json={})

    rc = main(["--push"])
    assert rc == 0
    assert paths["seen"].exists(), "--push did not write seen.json"


def test_dry_run_without_ledger_renders_zero_cashflow_without_notes_noise(
    tmp_path, monkeypatch, requests_mock, capsys
):
    """Ledger is optional — running with no ledger.csv should produce a clean
    digest: Cashflow shows zeros, and no Data-gap / exception line mentions
    the ledger."""
    paths = _write_files(tmp_path)
    paths["ledger"] = tmp_path / "no_ledger.csv"  # never created
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)

    rc = main(["--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out

    assert "今日：+0.00 USD | +0.00 CHF" in out
    assert "本月累計：+0.00 USD | +0.00 CHF" in out
    assert "餘額：USD 0.00 | CHF 0.00" in out
    assert "ledger: file not found" not in out
    assert "資料缺漏：帳本" not in out


PUBLIC_DOW_HTML = (
    Path(__file__).parent / "fixtures" / "public_bond_dow.html"
).read_text(encoding="utf-8")

DOW_POSITION = (
    "bond,Dow,US260543BY86,,131000,9.40,2039-05-15,"
    "132.7100,173850.10,12314.00,6157.00,5.82,7.0831,5/15;11/15\n"
)


def _quotable_files(tmp_path: Path, monkeypatch, price_row: str) -> None:
    """Point the CLI at a one-bond book plus a prices.csv fallback."""
    positions = tmp_path / "positions_dow.csv"
    positions.write_text(
        "instrument_type,issuer_or_name,isin_or_code,trade_date,quantity,"
        "coupon_rate_pct,maturity,buy_price,cost,annual_interest,"
        "semiannual_interest,yield_pct_table,current_yield_pct,coupon_dates\n"
        + DOW_POSITION,
        encoding="utf-8",
    )
    prices = tmp_path / "prices.csv"
    prices.write_text("isin_or_code,price,as_of\n" + price_row, encoding="utf-8")
    monkeypatch.setenv("POSITIONS_PATH", str(positions))
    monkeypatch.setenv("PRICES_PATH", str(prices))
    monkeypatch.setenv("FETCH_QUOTES", "1")


def test_live_quote_supersedes_the_stored_price(
    tmp_path, monkeypatch, requests_mock, capsys
):
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    _quotable_files(tmp_path, monkeypatch, "US260543BY86,120.0000,2026-04-01\n")
    requests_mock.get(
        "https://public.com/bonds/260543by8", text=PUBLIC_DOW_HTML
    )

    assert main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    # Today's 130.69 wins over the stale 120.00 sitting in the file, and the
    # header dates the section to the run rather than to the file.
    assert "130.69" in out
    assert "120.00" not in out
    assert "報價日 2026-04-25" in out


def test_older_live_quote_keeps_the_newer_stored_price(
    tmp_path, monkeypatch, requests_mock, capsys
):
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    _quotable_files(tmp_path, monkeypatch, "US260543BY86,125.0000,2026-04-24\n")
    monkeypatch.setattr(
        main_module,
        "fetch_quotes",
        lambda _path, _today: (
            {
                "US260543BY86": PricePoint(
                    Decimal("120.00"), date(2026, 4, 20)
                )
            },
            [],
        ),
    )

    assert main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "125.00" in out
    assert "120.00" not in out
    assert "live quote dated 2026-04-20 is older than fallback 2026-04-24" in out


def test_failed_fetch_falls_back_to_the_file_with_its_older_date(
    tmp_path, monkeypatch, requests_mock, capsys
):
    """The whole point of keeping prices.csv: a broken scrape degrades to
    stale-but-labelled, never to a blank section or an invented number."""
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    _quotable_files(tmp_path, monkeypatch, "US260543BY86,120.0000,2026-04-01\n")
    requests_mock.get("https://public.com/bonds/260543by8", status_code=500)

    assert main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "120.00" in out
    # 2026-04-01 against a 2026-04-25 digest is well past the stale threshold.
    assert "報價日 2026-04-01，已 24 天未更新" in out
    assert "quotes US260543BY86" in out


def test_quotes_can_be_switched_off_entirely(
    tmp_path, monkeypatch, requests_mock, capsys
):
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    _quotable_files(tmp_path, monkeypatch, "US260543BY86,120.0000,2026-04-01\n")
    monkeypatch.setenv("FETCH_QUOTES", "0")

    assert main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "120.00" in out
    assert not any("public.com" in r.url for r in requests_mock.request_history)


def test_quotes_accepts_false_as_disabled(
    tmp_path, monkeypatch, requests_mock, capsys
):
    paths = _write_files(tmp_path)
    _setup_env(monkeypatch, paths)
    _setup_http(requests_mock)
    _quotable_files(tmp_path, monkeypatch, "US260543BY86,120.0000,2026-04-01\n")
    monkeypatch.setenv("FETCH_QUOTES", "false")

    assert main(["--dry-run"]) == 0
    assert "120.00" in capsys.readouterr().out
    assert not any("public.com" in r.url for r in requests_mock.request_history)


def test_invalid_fetch_quotes_exits_before_collecting(monkeypatch, capsys):
    monkeypatch.setenv("FETCH_QUOTES", "sometimes")
    monkeypatch.setattr(
        main_module,
        "build_digest",
        lambda **kwargs: pytest.fail("collectors should not run"),
    )

    assert main(["--dry-run"]) == 2
    assert "invalid FETCH_QUOTES" in capsys.readouterr().err
