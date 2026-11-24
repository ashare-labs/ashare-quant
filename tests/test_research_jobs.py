"""End-to-end tests for independent Python research runs (`/api/v1/research` + MCP `run_research`)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from datetime import date, timedelta
from types import SimpleNamespace

from ashare_data.financials.tables import TABLES
from ashare_data.storage.financial_release import table_set_hash
from ashare_data.storage.local_daily import LocalDailyStore
from ashare_data.storage.market_release import MarketRelease, ReleaseWriter, connection
from fastapi.testclient import TestClient
from mcp import Client

from ashare_quant.api import create_app
from ashare_quant.mcp.client import Backend, Settings
from ashare_quant.mcp.server import create_server
from ashare_quant.tasks.worker import work_one
from tests.support.daily_release import fixed_release as fixed_release
from tests.support.mcp_transport import call, collect, serving


def _build_multi_year_release(root, *, terminal_close_600900: float = 28.00):
    """Construct a 5-year (>1,250 sessions) MarketRelease with 600900.XSHG and 601088.XSHG."""
    start = date(2021, 1, 4)
    end = date(2025, 12, 31)
    days = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur += timedelta(days=1)

    securities = [
        ("600900.XSHG", "长江电力", 19.00, terminal_close_600900),
        ("601088.XSHG", "中国神华", 18.00, 39.50),
    ]
    dividends = {
        "600900.XSHG": [
            ("2021-07-08", "2021-07-09", "2021-07-09", "0.70"),
            ("2022-07-14", "2022-07-15", "2022-07-15", "0.8153"),
            ("2023-07-13", "2023-07-14", "2023-07-14", "0.8533"),
            ("2024-07-18", "2024-07-19", "2024-07-19", "0.82"),
            # Ex-dividend before 2025-12-31, paid in Jan 2026 (tests ex-unpaid disclosure!)
            ("2025-12-25", "2025-12-26", "2026-01-06", "0.21"),
        ],
        "601088.XSHG": [
            ("2021-06-24", "2021-06-25", "2021-06-25", "1.81"),
            ("2022-07-04", "2022-07-05", "2022-07-05", "2.54"),
            ("2023-07-06", "2023-07-07", "2023-07-07", "2.55"),
            ("2024-07-09", "2024-07-10", "2024-07-10", "2.26"),
        ],
    }

    with ReleaseWriter(root, free_reserve_bytes=0) as writer:
        work_dir = root / f"work-{int(terminal_close_600900 * 100)}"
        store = LocalDailyStore(work_dir)
        db = store.db
        db.executescript(
            """
            CREATE TABLE release_instruments(instrument_id INTEGER,security TEXT,name TEXT);
            CREATE TABLE release_identifiers(security TEXT,instrument_id INTEGER);
            CREATE TABLE release_issuers(issuer_id TEXT PRIMARY KEY,body TEXT);
            CREATE TABLE release_issuer_instruments(issuer_id TEXT,instrument_id INTEGER);
            CREATE TABLE batch_inputs(batch_id INTEGER,input_id TEXT);
            CREATE TABLE source_aliases(instrument_id INTEGER,source_version TEXT);
            CREATE TABLE release_daily_summary(instrument_id INTEGER,source TEXT,rows INTEGER,first TEXT,last TEXT);
            CREATE TABLE source_assets(asset_id TEXT PRIMARY KEY,body TEXT);
            CREATE TABLE data_batches(batch_id INTEGER PRIMARY KEY,batch_key TEXT,release_id INTEGER,
                parser_sha256 TEXT,mapping_sha256 TEXT,body TEXT);
            """
        )
        db.execute(
            "INSERT INTO data_batches VALUES(1,'fixture',1,'fixture','fixture',?)",
            [json.dumps({"manifest": {"target_start": "2020-01-01", "target_end": "2026-12-31"}})],
        )
        db.executemany("INSERT INTO calendar VALUES(?,'constructed',NULL)", [(d,) for d in days])
        for n, (sid, name, _, _) in enumerate(securities, 1):
            symbol = "sh" + sid[:6]
            db.execute("INSERT INTO release_instruments VALUES(?,?,?)", [n, sid, name])
            db.execute("INSERT INTO release_identifiers VALUES(?,?)", [sid, n])
            db.execute(
                "INSERT INTO release_daily_summary VALUES(?,'constructed',?,?,?)",
                [n, len(days), days[0], days[-1]],
            )
            db.execute(
                "INSERT INTO listing_facts VALUES(?,?,'2003-11-18',NULL,'{}','2026-01-01',NULL)",
                [sid, symbol],
            )
        db.commit()
        store.close()

        c = connection(memory="128MB", threads=1)
        c.execute(
            """CREATE TABLE prices(series_id INTEGER,instrument_id INTEGER,trade_date DATE,
            open_price DECIMAL(18,6),high_price DECIMAL(18,6),low_price DECIMAL(18,6),
            close_price DECIMAL(18,6),volume_shares BIGINT,turnover_cny DOUBLE,batch_id INTEGER,
            source_symbol VARCHAR,source VARCHAR,row_hash VARCHAR,response_id VARCHAR,
            observed_at VARCHAR,preclose VARCHAR,tradestatus VARCHAR,is_st VARCHAR)"""
        )
        files = []
        span = max(1, len(days) - 1)
        for n, (sid, _, p_start, p_end) in enumerate(securities, 1):
            symbol = "sh" + sid[:6]
            closes = [round(p_start + (p_end - p_start) * (i / span), 2) for i in range(len(days))]
            closes[0] = p_start
            closes[-1] = p_end
            rows = [
                (
                    1,
                    n,
                    d,
                    closes[i],
                    round(closes[i] + 0.1, 2),
                    round(closes[i] - 0.1, 2),
                    closes[i],
                    500_000,
                    round(500_000 * closes[i], 2),
                    1,
                    symbol,
                    "constructed",
                    f"{sid}:{d}",
                    None,
                    "2026-01-01T00:00:00+00:00",
                    str(closes[max(0, i - 1)]),
                    "1",
                    "0",
                )
                for i, d in enumerate(days)
            ]
            c.executemany("INSERT INTO prices VALUES(" + ",".join("?" for _ in rows[0]) + ")", rows)
            item = writer.parquet(
                c, "SELECT * FROM prices WHERE instrument_id=?", [n], f"bars{n}"
            )
            files.append(
                dict(
                    item,
                    table="bars_1d",
                    series_id=1,
                    instrument_id=n,
                    rows=len(rows),
                    first_date=days[0],
                    last_date=days[-1],
                    duplicate_keys=0,
                )
            )

        coverage, captures, actions = [], [], []
        for n, (sid, _, _, _) in enumerate(securities, 1):
            sec_divs = dividends[sid]
            for source in ("sina_actions", "sina_structure"):
                key = f"{sid}:{source}"
                coverage.append(
                    dict(
                        coverage_id=key,
                        batch_key="fixture",
                        task_id=key,
                        source=source,
                        security=sid,
                        source_state="complete",
                        input_rows=len(sec_divs),
                        mapped_rows=len(sec_divs),
                        quarantined_rows=0,
                        coverage_json=json.dumps(
                            dict(
                                source_status="parsed_provider_tables",
                                counts={"actions": len(sec_divs)},
                                table_states={
                                    tname: dict(
                                        state="business_rows_observed",
                                        explicit_empty_marker=True,
                                    )
                                    for tname in ("sharebonus_1", "sharebonus_2")
                                },
                            )
                        ),
                    )
                )
                captures.append(
                    dict(
                        capture_id=key,
                        batch_key="fixture",
                        task_id=key,
                        source=source,
                        observed_at="2026-01-10T00:00:00+00:00",
                        source_state="complete",
                    )
                )
            for idx, (rec_d, ex_d, pay_d, cash) in enumerate(sec_divs, 1):
                actions.append(
                    dict(
                        instrument_id=n,
                        security=sid,
                        event_id=f"{sid}-div-{idx}",
                        event_type="distribution",
                        implemented=True,
                        source="sina_actions",
                        source_revision_id="constructed",
                        source_fields_json=json.dumps(
                            dict(
                                fields={
                                    "announcement_date": rec_d,
                                    "record_date": rec_d,
                                    "ex_date": ex_d,
                                    "payment_date": pay_d,
                                    "cash_per_share": cash,
                                    "bonus_share_ratio": "0",
                                    "capitalization_share_ratio": "0",
                                }
                            )
                        ),
                    )
                )

        evidence = []
        for index, (table, rows) in enumerate(
            {
                "meta.financial_coverage": coverage,
                "meta.financial_captures": captures,
                "corporate_action.events": actions,
            }.items()
        ):
            schema, name = TABLES[table], f"refs{index}"
            c.execute(
                "CREATE TABLE "
                + name
                + "("
                + ",".join(f"{k} {v}" for k, v in schema.items())
                + ")"
            )
            c.executemany(
                "INSERT INTO " + name + " VALUES(" + ",".join("?" for _ in schema) + ")",
                [[r.get(k) for k in schema] for r in rows],
            )
            item = writer.parquet(c, "SELECT * FROM " + name, [], name)
            evidence.append(
                dict(
                    item,
                    kind="financial_table",
                    table=table,
                    rows=len(rows),
                    partition_key="fixture",
                    key_value_mismatches=0,
                )
            )
        c.close()

        contract = dict(
            schema="ad.financial-tables.v1",
            table_names=list(TABLES),
            candidate_ids=[],
            table_set_sha256=table_set_hash(evidence),
        )
        with sqlite3.connect(work_dir / "daily.sqlite3") as db:
            db.execute("CREATE TABLE release_contracts(name TEXT PRIMARY KEY,body TEXT)")
            db.execute(
                "INSERT INTO release_contracts VALUES('financial_reference_tables',?)",
                [json.dumps(contract)],
            )
            db.commit()
        db.close()
        meta = writer.object(work_dir / "daily.sqlite3", "sqlite3")
        parent = MarketRelease(root).release_id if (root / "current.json").exists() else None
        writer.publish(
            dict(
                metadata=meta,
                files=files,
                evidence=evidence,
                financial_reference_tables=contract,
                financial_table_validation={"table_set_sha256": contract["table_set_sha256"]},
                input_dispositions={"constructed": {"input_rows": 1, "adopted": 1}},
            ),
            expected_parent=parent,
        )
    return MarketRelease(root), days


DIVIDEND_RESEARCH_SCRIPT = """from aquant.research import *
import matplotlib.pyplot as plt
import pandas as pd

security = normalize_code(str(get_param("security", "600900.XSHG")))
start_date = str(get_param("start_date", "2021-01-04"))
end_date = str(get_param("end_date", "2025-12-31"))

print(f"Running dividend research for {security} ({start_date}..{end_date})")
log.info("querying trade days, daily bars, and corporate dividends")

trade_days = get_trade_days(start_date=start_date, end_date=end_date)
info = get_security_info(security)
prices = get_price(security, start_date=start_date, end_date=end_date, fields=["close"], fq=None)
divs = get_dividends(security, start_date=start_date, end_date=end_date, date_field="ex_date")

buy_date = prices.index[0].strftime("%Y-%m-%d")
last_date = prices.index[-1].strftime("%Y-%m-%d")
p0 = float(prices["close"].iloc[0])
p_end = float(prices["close"].iloc[-1])

paid = divs.loc[divs["payment_date"].notna() & (divs["payment_date"] <= last_date)]
unpaid = divs.loc[divs["ex_date"].notna() & (divs["ex_date"] <= last_date) & ((divs["payment_date"].isna()) | (divs["payment_date"] > last_date))]

cashflows = [(buy_date, -p0)]
for _, row in paid.iterrows():
    cashflows.append((row["payment_date"], float(row["cash_per_share"])))
cashflows.append((last_date, p_end))
ann_xirr = xirr(cashflows) * 100.0

emit_text(
    f"{info['display_name']}（{security}）在 {buy_date} 至 {last_date}（共 {len(trade_days)} 个交易日）"
    f"期间共除息 {len(divs)} 次，其中期末前已实际派息到账 {len(paid)} 次，期末已除息未到账 {len(unpaid)} 次。",
    title="结论与口径说明",
)
emit_metric(
    "年化含息回报（XIRR）",
    f"{ann_xirr:.2f}%",
    note="实际到账分红按派息日作为现金流计入，期末按收盘价清算，与红利再投资区分",
)
emit_metric(
    "已到账每股分红合计",
    round(float(paid["cash_per_share"].sum()), 4),
    unit="元/股",
    note="不含期末已除息尚未到派息日的分红",
)
emit_table(
    divs[["ex_date", "record_date", "payment_date", "cash_per_share", "cash_per_10_shares", "bonus_share_ratio", "capitalization_share_ratio"]],
    title="历年分红除息明细",
    note="数据源自正式库公司行为表（税前每股派息）",
)

cum_cash = pd.Series(0.0, index=prices.index)
for _, row in paid.iterrows():
    cum_cash.loc[prices.index >= pd.Timestamp(row["payment_date"])] += float(row["cash_per_share"])

sampled = prices.iloc[::20].copy()
sampled_cash = cum_cash.reindex(sampled.index).fillna(0.0)
curve = pd.DataFrame(
    {
        "含息累计回报（分红留现不复投）": ((sampled["close"] + sampled_cash) / p0 - 1.0) * 100.0,
        "纯价格累计回报": (sampled["close"] / p0 - 1.0) * 100.0,
    },
    index=[ts.strftime("%Y-%m-%d") for ts in sampled.index],
).round(2)
emit_line_chart(
    curve,
    title="含息累计回报（分红留现不复投）vs 纯价格累计回报",
    y_unit="%",
    note=f"期末已除息未到账分红（{len(unpaid)} 笔）未计入已到账现金流；分红留现不复投。",
)

annual_bar = divs.assign(year=divs["ex_date"].str.slice(0, 4)).groupby("year", as_index=True)["cash_per_share"].sum().to_frame("每股派息")
emit_bar_chart(annual_bar, title="历年每股派息柱状图", y_unit="元/股")

fig, ax = plt.subplots(figsize=(4, 2))
ax.plot([0, 1], [p0, p_end])
ax.set_title("Price Span")
emit_figure(fig, title="Matplotlib PNG 示意图", fmt="png")
plt.close(fig)
"""


def _configure_app_release(app, release_holder: dict, monkeypatch, *, data_root=None):
    def _product_call(fn):
        return fn(SimpleNamespace(release=release_holder["current"]))

    resolved_root = data_root or app.state.research_jobs.repo.store.path.parent
    cfg = SimpleNamespace(
        document={"profiles": {"product": {}}},
        profile="product",
        data_root=resolved_root,
    )
    product = SimpleNamespace(
        call=_product_call,
        configured=lambda: cfg,
        local_configured=lambda: cfg,
    )
    app.state.product = product
    app.state.research_jobs.product = product
    app.state.python_jobs.product = product
    monkeypatch.setattr(app.state.python_jobs, "environment", lambda **_: "a" * 64)


def test_changjiang_power_5y_dividend_research_mcp_and_release_reuse(tmp_path, monkeypatch):
    market_root = tmp_path / "market-store"
    release_v1, days = _build_multi_year_release(market_root, terminal_close_600900=27.36)
    assert len(days) > 1250  # Exceeds the 520-session backtest history cap

    app = create_app(str(tmp_path / "control.sqlite3"), diagnostics_configuration={})
    release_holder = {"current": release_v1}
    _configure_app_release(app, release_holder, monkeypatch)
    monkeypatch.setenv("QUANT_WEB_URL", "http://127.0.0.1:41846/")

    stop_worker = threading.Event()

    def background_worker():
        while not stop_worker.is_set():
            if not work_one(app.state.tasks):
                time.sleep(0.03)

    worker_thread = threading.Thread(target=background_worker, daemon=True)
    worker_thread.start()

    try:
        with serving(app) as url:
            backend = Backend(Settings(url))
            # Make /api/v1/product/config report configured=True for get_environment if called
            mcp = create_server(backend)
            with serving(mcp.streamable_http_app(stateless_http=True, json_response=True)) as mcp_url:

                async def scenario():
                    async with Client(mcp_url + "/mcp") as client:
                        params_600900 = {
                            "security": "600900.XSHG",
                            "start_date": "2021-01-04",
                            "end_date": "2025-12-31",
                        }
                        res = await call(
                            client,
                            "run_research",
                            name="长江电力过去五年含分红回报与历年分红明细",
                            source=DIVIDEND_RESEARCH_SCRIPT,
                            parameters=params_600900,
                            preview_rows=3,
                            wait_seconds=30.0,
                        )
                        assert res["state"] == "succeeded", json.dumps(res.get("failure"), ensure_ascii=False)
                        job_id = res["job_id"]
                        assert res["result_url"] == f"http://127.0.0.1:41846/research-results.html?job={job_id}"
                        assert res["release"]["release_id"] == release_v1.release_id

                        # Idempotent retry with identical arguments returns the exact same job_id
                        dup = await call(
                            client,
                            "run_research",
                            name="长江电力过去五年含分红回报与历年分红明细",
                            source=DIVIDEND_RESEARCH_SCRIPT,
                            parameters=params_600900,
                            preview_rows=3,
                            wait_seconds=30.0,
                        )
                        assert dup["job_id"] == job_id

                        # Verify conclusions, complete metrics, table total_rows vs returned_rows, and charts
                        assert len(res["conclusions"]) == 1
                        assert "长江电力（600900.XSHG）" in res["conclusions"][0]["content"]
                        assert len(res["metrics"]) == 2
                        assert res["metrics"][0]["name"] == "年化含息回报（XIRR）"
                        assert res["metrics"][0]["value"] == "10.79%"
                        assert "派息日" in res["metrics"][0]["note"]

                        assert len(res["tables"]) == 1
                        tbl = res["tables"][0]
                        assert tbl["title"] == "历年分红除息明细"
                        assert tbl["total_rows"] == 5
                        assert tbl["returned_rows"] == 3
                        assert tbl["truncated"] is True
                        assert len(tbl["rows"]) == 3

                        # Full 5 rows can be paged via get_run_details(section='research_tables')
                        full_rows = await collect(
                            client,
                            "get_run_details",
                            run_id=job_id,
                            section="research_tables",
                            table_index=0,
                        )
                        assert len(full_rows) == 5

                        # Print/log output is isolated in research_logs, never in blocks
                        assert res["log_count"] == 2
                        r_logs = await collect(
                            client, "get_run_details", run_id=job_id, section="research_logs"
                        )
                        assert len(r_logs) == 2
                        assert "Running dividend research" in r_logs[0]["message"]

                        # Charts include line chart, bar chart, and PNG figure metadata (without raw base64 bloat)
                        assert [c["kind"] for c in res["charts"]] == ["chart", "chart", "figure"]
                        assert res["charts"][0]["chart_type"] == "line"
                        assert "data_base64" not in json.dumps(res)

                        # Zero fake 0% records in strategy backtest lists!
                        py_jobs = await backend.request("GET", "/api/v1/python/jobs")
                        assert py_jobs["items"] == []
                        py_bts = await backend.request("GET", "/api/v1/python/backtests")
                        assert py_bts["total"] == 0 and py_bts["items"] == []

                        # Re-running with modified parameter (601088.XSHG) creates a new task without overwriting
                        res_shenhua = await call(
                            client,
                            "run_research",
                            name="中国神华过去五年含分红回报与历年分红明细",
                            source=DIVIDEND_RESEARCH_SCRIPT,
                            parameters={**params_600900, "security": "601088.XSHG"},
                            wait_seconds=30.0,
                        )
                        assert res_shenhua["state"] == "succeeded"
                        assert res_shenhua["job_id"] != job_id
                        assert res_shenhua["tables"][0]["total_rows"] == 4
                        assert res_shenhua["tables"][0]["returned_rows"] == 4
                        assert res_shenhua["tables"][0]["truncated"] is False

                        # Publish a newer formal release (v2) where 600900 terminal close is higher
                        release_v2, _ = _build_multi_year_release(
                            market_root, terminal_close_600900=31.00
                        )
                        assert release_v2.release_id != release_v1.release_id
                        release_holder["current"] = release_v2
                        app.state.research_catalogue_read = type(
                            app.state.research_catalogue_read
                        )()

                        # Default re-run with IDENTICAL name, source, parameters and omitted idempotency_key
                        # MUST run a fresh task bound to current formal release (v2), never returning old v1 job!
                        res_v2 = await call(
                            client,
                            "run_research",
                            name="长江电力过去五年含分红回报与历年分红明细",
                            source=DIVIDEND_RESEARCH_SCRIPT,
                            parameters=params_600900,
                            wait_seconds=30.0,
                        )
                        assert res_v2["job_id"] != job_id
                        assert res_v2["release"]["release_id"] == release_v2.release_id
                        assert res_v2["metrics"][0]["value"] != "10.79%"

                        # Repeating again on the same v2 release still deduplicates idempotently
                        res_v2_dup = await call(
                            client,
                            "run_research",
                            name="长江电力过去五年含分红回报与历年分红明细",
                            source=DIVIDEND_RESEARCH_SCRIPT,
                            parameters=params_600900,
                            wait_seconds=30.0,
                        )
                        assert res_v2_dup["job_id"] == res_v2["job_id"]

                        # Explicit reuse_release_from pins original release (v1) and reproduces 10.79%
                        res_pinned = await call(
                            client,
                            "run_research",
                            name="长江电力过去五年含分红回报与历年分红明细",
                            source=DIVIDEND_RESEARCH_SCRIPT,
                            parameters=params_600900,
                            reuse_release_from=job_id,
                            wait_seconds=30.0,
                        )
                        assert res_pinned["job_id"] not in {job_id, res_v2["job_id"]}
                        assert res_pinned["release"]["release_id"] == release_v1.release_id
                        assert res_pinned["reused_release_from_job_id"] == job_id
                        assert res_pinned["metrics"][0]["value"] == "10.79%"

                        # Research list shows all 4 research runs and compare_runs works across them
                        listed = await call(client, "list_runs", kind="research")
                        assert listed["total"] == 4
                        compared = await call(
                            client, "compare_runs", run_ids=[job_id, res_shenhua["job_id"]]
                        )
                        assert compared["varying_parameters"] == {
                            "security": ["600900.XSHG", "601088.XSHG"]
                        }

                asyncio.run(scenario())
    finally:
        stop_worker.set()
        worker_thread.join(timeout=3)


def test_research_backtest_api_guard_and_failure_traceback(tmp_path, fixed_release, monkeypatch):
    release, _ = fixed_release
    app = create_app(str(tmp_path / "control.sqlite3"), diagnostics_configuration={})
    release_holder = {"current": release}
    _configure_app_release(app, release_holder, monkeypatch)
    client = TestClient(app)

    # 1. Calling order() inside research fails clearly and guides to run_backtest
    bad_order_resp = client.post(
        "/api/v1/research/jobs",
        json={
            "name": "误调下单接口",
            "idempotency_key": "res-bad-order",
            "source": 'from aquant import *\nprint("before order")\norder("600000.XSHG", 100)\n',
            "parameters": {},
        },
    )
    assert bad_order_resp.status_code == 201
    bad_id = bad_order_resp.json()["job_id"]
    assert work_one(app.state.tasks, bad_id) == bad_id

    failed_view = client.get(f"/api/v1/research/jobs/{bad_id}").json()
    assert failed_view["status"] == "failed"
    err = failed_view["error"]
    assert err["code"] == "RESEARCH_BACKTEST_API_UNSUPPORTED"
    assert err["source_file"] == "research.py"
    assert err["source_line"] == 3
    assert "run_backtest" in err["message"]
    assert 'File "research.py", line 3' in err["user_traceback"]
    assert err["research_logs"][0]["message"] == "before order"

    # Historical job view exposes pinned formal release even when failed or cancelled (no published result)
    expected_release = {
        "release_id": release.release_id,
        "manifest_sha256": str(release.sha256),
    }
    failed_hist = client.get(f"/api/v1/history/jobs/{bad_id}").json()
    assert failed_hist["status"] == "failed"
    assert failed_hist["result"] is None
    assert failed_hist["release"] == expected_release

    cancel_create = client.post(
        "/api/v1/research/jobs",
        json={
            "name": "待取消研究任务",
            "idempotency_key": "res-to-cancel",
            "source": "from aquant.research import *\nemit_metric('x', 1)\n",
            "parameters": {"security": "600000.XSHG"},
        },
    )
    assert cancel_create.status_code == 201
    cancel_id = cancel_create.json()["job_id"]
    cancelled = client.post(f"/api/v1/research/jobs/{cancel_id}/cancel", json={}).json()
    assert cancelled["status"] == "cancelled"
    cancelled_hist = client.get(f"/api/v1/history/jobs/{cancel_id}").json()
    assert cancelled_hist["status"] == "cancelled"
    assert cancelled_hist["result"] is None
    assert cancelled_hist["release"] == expected_release

    # 2. Nested non-flat parameters are rejected at HTTP 422
    nested_resp = client.post(
        "/api/v1/research/jobs",
        json={
            "name": "嵌套参数校验",
            "idempotency_key": "res-nested-param",
            "source": "x = 1\n",
            "parameters": {"nested": {"a": 1}},
        },
    )
    assert nested_resp.status_code == 422


def test_research_multi_security_svg_figure_and_async_polling(tmp_path, fixed_release, monkeypatch):
    release, days = fixed_release
    app = create_app(str(tmp_path / "control.sqlite3"), diagnostics_configuration={})
    release_holder = {"current": release}
    _configure_app_release(app, release_holder, monkeypatch)

    script = """from aquant.research import *

secs = get_all_securities(["stock"])
prices = get_price(["600000.XSHG", "000001.XSHE"], start_date=get_param("start"), end_date=get_param("end"), fields=["close", "money"])
emit_metric("覆盖标的数", int(len(secs)))
emit_table(prices.head(8), title="多标的日线合并预览")
emit_figure('<svg xmlns="http://www.w3.org/2000/svg" width="120" height="40"><rect width="120" height="40" fill="#eef"/></svg>', title="SVG 矢量图")
"""
    with serving(app) as url:
        backend = Backend(Settings(url))
        mcp = create_server(backend)
        with serving(mcp.streamable_http_app(stateless_http=True, json_response=True)) as mcp_url:

            async def scenario():
                async with Client(mcp_url + "/mcp") as client:
                    # Submit with wait_seconds=0 -> returns immediately in queued state with result_url
                    submitted = await call(
                        client,
                        "run_research",
                        name="多标的与异步续查",
                        source=script,
                        parameters={"start": days[5], "end": days[15]},
                        wait_seconds=0.0,
                    )
                    assert submitted["state"] == "queued"
                    assert submitted["result_url"].endswith(
                        f"/research-results.html?job={submitted['job_id']}"
                    )
                    await asyncio.to_thread(work_one, app.state.tasks, submitted["job_id"])
                    completed = await call(client, "get_run", run_id=submitted["job_id"])
                    assert completed["state"] == "succeeded"
                    assert completed["metrics"][0] == {"name": "覆盖标的数", "value": 2}
                    assert completed["tables"][0]["total_rows"] == 8
                    assert completed["charts"][0]["media_type"] == "image/svg+xml"

            asyncio.run(scenario())


def test_research_large_30k_row_table_mcp_summary_polling_and_paged_details(
    tmp_path, fixed_release, monkeypatch
):
    """Regression for Finding 1: a 30,000-row table exceeding 32 MiB never breaks MCP run_research/get_run/get_run_details."""
    release, _ = fixed_release
    app = create_app(str(tmp_path / "control.sqlite3"), diagnostics_configuration={})
    release_holder = {"current": release}
    _configure_app_release(app, release_holder, monkeypatch)

    script = """from aquant.research import *
import pandas as pd

n = int(get_param("rows", 30000))
pad = "X" * 1150
df = pd.DataFrame({
    "row_id": list(range(n)),
    "security": ["600000.XSHG" if i % 2 == 0 else "000001.XSHE" for i in range(n)],
    "score": [round(i * 0.001, 4) for i in range(n)],
    "detail": [f"row-{i:05d}-{pad}" for i in range(n)],
})
emit_text("三万行全样本扫描已完成，MCP 仅拉取有界摘要。", title="结论与口径说明")
emit_metric("样本总行数", n, unit="行")
emit_table(df, title="三万行样本大表")
"""
    stop_worker = threading.Event()

    def background_worker():
        while not stop_worker.is_set():
            if not work_one(app.state.tasks):
                time.sleep(0.03)

    worker_thread = threading.Thread(target=background_worker, daemon=True)
    worker_thread.start()

    try:
        with serving(app) as url:
            backend = Backend(Settings(url))
            mcp = create_server(backend)
            with serving(
                mcp.streamable_http_app(stateless_http=True, json_response=True)
            ) as mcp_url:

                async def scenario():
                    async with Client(mcp_url + "/mcp") as client:
                        res = await call(
                            client,
                            "run_research",
                            name="三万行大表回归验证",
                            source=script,
                            parameters={"rows": 30000},
                            preview_rows=20,
                            wait_seconds=60.0,
                        )
                        assert res["state"] == "succeeded", res
                        job_id = res["job_id"]

                        # Confirm published.json genuinely exceeds MCP Backend's 32 MiB HTTP cap
                        job_dir = app.state.research_jobs.directory(job_id)
                        published_size = (job_dir / "published.json").stat().st_size
                        brief_size = (job_dir / "brief.json").stat().st_size
                        assert published_size > 35 * 1024 * 1024
                        assert brief_size <= 512 * 1024

                        # Conclusions, metrics, and bounded preview arrive intact
                        assert res["conclusions"][0]["content"].startswith("三万行全样本扫描已完成")
                        assert res["metrics"][0]["name"] == "样本总行数"
                        assert res["metrics"][0]["value"] == 30000
                        tbl = res["tables"][0]
                        assert tbl["total_rows"] == 30000
                        assert tbl["returned_rows"] == 20
                        assert tbl["truncated"] is True
                        assert tbl["rows"][0]["row_id"] == 0
                        assert tbl["rows"][19]["row_id"] == 19

                        # Polling by run_id (long-running continuation path) also succeeds without pulling /result
                        polled = await call(
                            client, "get_run", run_id=job_id, preview_rows=10
                        )
                        assert polled["state"] == "succeeded"
                        assert polled["conclusions"][0]["title"] == "结论与口径说明"
                        assert polled["tables"][0]["total_rows"] == 30000
                        assert polled["tables"][0]["returned_rows"] == 10
                        assert polled["tables"][0]["truncated"] is True

                        # Paging details via section='research_tables' slices server-side <= 64 KiB
                        page1 = await call(
                            client,
                            "get_run_details",
                            run_id=job_id,
                            section="research_tables",
                            table_index=0,
                            limit=50,
                        )
                        assert page1["total"] == 30000
                        assert page1["offset"] == 0
                        assert len(page1["items"]) > 0
                        assert page1["next_cursor"] is not None

                        page2 = await call(
                            client,
                            "get_run_details",
                            run_id=job_id,
                            section="research_tables",
                            table_index=0,
                            limit=50,
                            cursor=page1["next_cursor"],
                        )
                        assert page2["total"] == 30000
                        assert page2["offset"] == len(page1["items"])
                        assert page2["items"][0]["row_id"] == len(page1["items"])

                asyncio.run(scenario())
    finally:
        stop_worker.set()
        worker_thread.join(timeout=3)


def test_research_reuse_release_preserves_none_or_original_factors_strictly(
    tmp_path, fixed_release, monkeypatch
):
    """Regression for Finding 2b: reuse_release_from never silently attaches current factors when source job had none."""
    import zipfile

    from ashare_data import Store
    from ashare_data.providers.cmes import CMESFactorView, import_cmes_factors

    release, days = fixed_release
    app = create_app(str(tmp_path / "control.sqlite3"), diagnostics_configuration={})
    release_holder = {"current": release}
    _configure_app_release(app, release_holder, monkeypatch)
    assert app.state.research_jobs.history_factors is None

    def _build_factor_binding(subdir: str, factor_scale: str) -> dict:
        f_root = tmp_path / subdir
        f_root.mkdir(parents=True, exist_ok=True)
        hfq_zip = f_root / "hfq.zip"
        qfq_zip = f_root / "qfq.zip"
        with zipfile.ZipFile(hfq_zip, "w") as zf:
            zf.writestr(
                "SH.600000.csv",
                f"date,hfq_factor\n{days[-1]},{factor_scale}\n1900-01-01,1\n",
            )
        with zipfile.ZipFile(qfq_zip, "w") as zf:
            zf.writestr(
                "SH.600000.csv",
                f"date,qfq_factor\n{days[-1]},1\n1900-01-01,{factor_scale}\n",
            )
        store = Store.init(f_root / "factor-store")
        dataset_id = import_cmes_factors(
            store,
            hfq_path=hfq_zip,
            qfq_path=qfq_zip,
            members={"600000.XSHG": "SH.600000.csv"},
            through=days[-1],
        )
        view = CMESFactorView(store, dataset_id)
        return {
            "root": str(store.root.resolve()),
            "dataset_id": view.dataset_id,
            "description": view.describe(),
        }

    stop_worker = threading.Event()

    def background_worker():
        while not stop_worker.is_set():
            if not work_one(app.state.tasks):
                time.sleep(0.03)

    worker_thread = threading.Thread(target=background_worker, daemon=True)
    worker_thread.start()

    raw_script = f"""from aquant.research import *
df = get_price("600000.XSHG", start_date="{days[0]}", end_date="{days[2]}", fields=["close"], fq=None)
emit_metric("raw_first_close", round(float(df["close"].iloc[0]), 4))
"""
    pre_script = f"""from aquant.research import *
df = get_price("600000.XSHG", start_date="{days[0]}", end_date="{days[-1]}", fields=["close"], fq="pre")
emit_metric("pre_first_close", round(float(df["close"].iloc[0]), 4))
"""

    try:
        with serving(app) as url:
            backend = Backend(Settings(url))
            mcp = create_server(backend)
            with serving(
                mcp.streamable_http_app(stateless_http=True, json_response=True)
            ) as mcp_url:

                async def scenario():
                    async with Client(mcp_url + "/mcp") as client:
                        # 1. Run job_no_factors when history_factors is None
                        job_no_factors = await call(
                            client,
                            "run_research",
                            name="无复权因子基线任务",
                            source=raw_script,
                            parameters={"security": "600000.XSHG"},
                            wait_seconds=30.0,
                        )
                        assert job_no_factors["state"] == "succeeded"

                        # 2. Configure factor dataset V1 on the current environment
                        factors_v1 = _build_factor_binding("factors-v1", "2")
                        app.state.research_jobs.history_factors = factors_v1
                        app.state.research_catalogue_read = type(
                            app.state.research_catalogue_read
                        )()

                        # Omitting idempotency_key with identical raw_script + parameters now runs a fresh job
                        # because history_factors_dataset_id changed in the formal environment!
                        job_after_factor_cfg = await call(
                            client,
                            "run_research",
                            name="无复权因子基线任务",
                            source=raw_script,
                            parameters={"security": "600000.XSHG"},
                            wait_seconds=30.0,
                        )
                        assert job_after_factor_cfg["job_id"] != job_no_factors["job_id"]

                        # Default new job can query fq='pre' using V1 factors
                        job_v1_pre = await call(
                            client,
                            "run_research",
                            name="前复权V1任务",
                            source=pre_script,
                            parameters={"security": "600000.XSHG"},
                            wait_seconds=30.0,
                        )
                        assert job_v1_pre["state"] == "succeeded"
                        v1_pre_close = job_v1_pre["metrics"][0]["value"]

                        # 3. Reusing release from job_no_factors MUST keep history_factors=None
                        # instead of silently substituting current factors_v1!
                        reused_none = await call(
                            client,
                            "run_research",
                            name="沿用无因子原任务测试前复权",
                            source=pre_script,
                            parameters={"security": "600000.XSHG"},
                            reuse_release_from=job_no_factors["job_id"],
                            wait_seconds=30.0,
                        )
                        assert reused_none["state"] == "failed"
                        assert reused_none["failure"]["code"] == "RESEARCH_RUN_FAILED"
                        assert reused_none["failure"]["cause_code"] == "AQUANT_ADJUSTMENT_UNAVAILABLE"
                        reused_manifest = await backend.request(
                            "GET",
                            f"/api/v1/research/jobs/{reused_none['job_id']}/manifest",
                        )
                        assert reused_manifest["session"]["history_factors"] is None

                        # 4. Switch current environment to factor dataset V2 (qfq_early=4);
                        # reusing job_v1_pre MUST preserve V1's frozen factors and exact pre_first_close!
                        factors_v2 = _build_factor_binding("factors-v2", "4")
                        app.state.research_jobs.history_factors = factors_v2
                        app.state.research_catalogue_read = type(
                            app.state.research_catalogue_read
                        )()

                        job_v2_pre = await call(
                            client,
                            "run_research",
                            name="前复权V2当前任务",
                            source=pre_script,
                            parameters={"security": "600000.XSHG"},
                            wait_seconds=30.0,
                        )
                        assert job_v2_pre["state"] == "succeeded"
                        assert job_v2_pre["metrics"][0]["value"] != v1_pre_close

                        reused_v1_pre = await call(
                            client,
                            "run_research",
                            name="沿用V1原任务复权对比",
                            source=pre_script,
                            parameters={"security": "600000.XSHG"},
                            reuse_release_from=job_v1_pre["job_id"],
                            wait_seconds=30.0,
                        )
                        assert reused_v1_pre["state"] == "succeeded"
                        assert reused_v1_pre["metrics"][0]["value"] == v1_pre_close

                asyncio.run(scenario())
    finally:
        stop_worker.set()
        worker_thread.join(timeout=3)


