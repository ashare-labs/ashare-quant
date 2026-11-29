"""Normal A宽 strategy/research entrypoints enforce the pinned release and both clocks."""

import sys
from datetime import datetime
from types import SimpleNamespace

from ashare_data.storage.market_release import MarketRelease
from ashare_data.storage.scheduled_facts import publish, row

from ashare_quant.backtests.minute.api import API
from ashare_quant.tasks.research.sdk import ResearchSession
from tests.support.daily_release import fixed_release as fixed_release


def test_scheduled_facts_research_and_strategy_worker(fixed_release, tmp_path, monkeypatch):
    base, days = fixed_release
    code = "600000.XSHG"
    report_period = "2023-12-31"
    day = days[8]
    later = days[17]
    cutoff = day + "T18:00:00+08:00"
    newer = later + "T18:00:00+08:00"
    def fact(kind, key, date, observed, source, body):
        return row(kind, code, key, date, observed, source, "a"*64, body)
    def filing(value, observed):
        return fact("filing", "lrb", report_period, observed, "sina",
                    dict(source_revision_id="v"+value, metrics=dict(net_profit=dict(value=value))))
    publish(base.root, [
        filing("10", cutoff), filing("20", newer),
        fact("security_status", "daily", day, cutoff, "baostock", dict(st=True, suspended=False)),
        fact("factor", "bao", day, cutoff, "baostock", dict(coefficients={"backAdjustFactor": "1.02"})),
    ])
    release = MarketRelease(base.root)
    session = ResearchSession(tmp_path, release.receipt(), {})
    for name in ("aquant", "aquant.research"):
        monkeypatch.setitem(sys.modules, name, sys.modules.get(name))
    session.bind_modules()
    ns = vars(sys.modules["aquant.research"])
    assert ns["get_financial_report"](code, "lrb", report_period, as_of=day) is None
    assert ns["get_financial_report"](code, "lrb", report_period, as_of=cutoff)["body"]["metrics"]["net_profit"]["value"] == "10"
    assert ns["get_security_status"](code, day, as_of=cutoff)["daily"]["body"]["st"] is True
    assert str(ns["get_adjustment_factor_event"](code, day, as_of=cutoff)["coefficients"]["backAdjustFactor"]) == "1.02"
    session.close()
    api = object.__new__(API)
    owner = SimpleNamespace(release=release)
    data = SimpleNamespace(owner=owner, securities=lambda ids: ids)
    api.host = SimpleNamespace(at=datetime.fromisoformat(day + "T15:00:00+08:00"), data=data)
    assert api.get_financial_report(code, "lrb", report_period) is None
    api.host.at = datetime.fromisoformat(cutoff)
    assert api.get_financial_report(code, "lrb", report_period)["body"]["metrics"]["net_profit"]["value"] == "10"
    api.host.at = datetime.fromisoformat(newer)
    assert api.get_financial_report(code, "lrb", report_period)["body"]["metrics"]["net_profit"]["value"] == "20"
