"""A宽 script API reads same formal membership pin and never looks ahead."""

import json
import sys

import pytest
from ashare_data.providers.free_updates import membership_history
from ashare_data.providers.free_updates.membership_history import stage_historical
from ashare_data.storage.market_release import MarketRelease
from ashare_data.storage.membership_release import publish
from fastapi.testclient import TestClient

from ashare_quant.tasks.research.sdk import ResearchSession
from tests.support.daily_release import daily_jobs as daily_jobs
from tests.support.daily_release import execute
from tests.support.daily_release import fixed_release as fixed_release


def test_membership_visible_in_research_and_backtest_scripts(daily_jobs, fixed_release, tmp_path):
    app, jobs, body = daily_jobs
    release, days = fixed_release
    prior_day, run_day = days[19:21]
    for kind, group in (("csi_index", "000300"), ("sw_industry", "801010.SI")):
        path = tmp_path / (group + ".json")
        path.write_text(json.dumps({
            "schema": "ad.reviewed_historical_membership.v1",
            "kind": kind, "group": group,
            "effective_from": prior_day, "effective_through": prior_day,
            "published_at": prior_day + "T15:31:00+08:00", "expected_count": 1,
            "members": [{"security": "600000.XSHG", "name": "Fixture"}],
            "evidence": {"authority": "Synthetic", "document_id": group,
                         "archive_url": "https://example.com/dated-archive/" + group},
        }))
        stage_historical(tmp_path / "staging", path)
    publish(release.root, sorted((tmp_path / "staging/snapshots").glob("*.json")))
    new = MarketRelease(release.root)
    jobs.product.call = lambda f: f(type("Owner", (), {"release": new})())

    original_modules = {name: sys.modules.get(name) for name in ("aquant", "aquant.research")}
    research = ResearchSession(tmp_path / "research", new.receipt(), {})
    try:
        scope = research.bind_modules()
        exec(f"""
from aquant.research import get_index_stocks, get_industry_stocks
assert get_index_stocks('000300.XSHG', '{prior_day}') == ['600000.XSHG']
assert get_industry_stocks('801010.SI', '{prior_day}') == ['600000.XSHG']
        """, scope)
        assert all(q["release_id"] == new.release_id for q in research.queries)
        assert all(q["snapshot_sha256"] for q in research.queries)
        with pytest.raises(ValueError, match="MEMBERSHIP_UNAVAILABLE.*missing"):
            research.get_index_stocks("000300", prior_day, as_of=prior_day + "T15:30:00+08:00")
    finally:
        research.close()
        for name, previous in original_modules.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous

    body.update(end_date=run_day, source="""
from aquant import *
def initialize(context):
    run_daily(verify, time='open')
def verify(context):
    assert get_index_stocks('000300.XSHG') == ['600000.XSHG']
    assert get_industry_stocks('801010.SI') == ['600000.XSHG']
    try:
        get_index_stocks('000300.XSHG', date=context.current_dt.date())
    except ValueError as exc:
        assert 'MEMBERSHIP_UNAVAILABLE' in str(exc) and 'missing' in str(exc)
    else:
        raise AssertionError('No same-day future membership')
""")
    with TestClient(app) as client:
        job = execute(client, jobs, body)
        assert job["status"] == "succeeded", job.get("error")


def test_research_records_stale_snapshot_and_missing_exact_day(fixed_release, tmp_path, monkeypatch):
    release, days = fixed_release
    earlier, target = days[19:21]
    at = earlier + "T18:00:00+08:00"
    staged = membership_history._write(tmp_path / "staging" / "snapshots", {
        "kind": "csi_index", "group": "000012", "status": "received", "historical": False,
        "members": [{"security": "600000.XSHG", "name": "Fixture"}], "expected_count": 1,
        "observed_at": at, "available_at": at, "effective_from": None, "effective_through": None,
        "receipts": [{"source": "synthetic fixture"}],
    })
    # Source replay is covered by the ashare-data suite; here verify the published
    # query and run audit through the research SDK with a real frozen release.
    monkeypatch.setattr(membership_history, "verify_current", lambda *_: None)
    publish(release.root, [staged])
    new = MarketRelease(release.root)
    research = ResearchSession(tmp_path / "research", new.receipt(), {})
    try:
        assert research.get_index_stocks("000012", target) == ["600000.XSHG"]
        receipt = research.queries[-1]
        assert receipt["date"] == target and receipt["snapshot_date"] == earlier
        assert receipt["age_days"] > 0 and receipt["stale"] is True
        assert receipt["exact_day_status"] == "missing" and receipt["release_id"] == new.release_id
        with pytest.raises(ValueError, match="MEMBERSHIP_UNAVAILABLE.*missing"):
            research.get_index_stocks("000012", earlier, as_of=earlier + "T17:59:59+08:00")
    finally:
        research.close()
