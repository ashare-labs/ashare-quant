"""Read raw minute quotes through the research SDK from a real pinned release."""
# ruff: noqa: F811
import pytest

from ashare_quant.tasks.research.sdk import ResearchSession
from tests.support.daily_release import IDS
from tests.support.daily_release import fixed_release as fixed_release


@pytest.mark.parametrize("fixed_release", [{"minutes": True}], indirect=True)
def test_research_minute_range_and_count(fixed_release, tmp_path):
    release, days = fixed_release
    sdk = ResearchSession(tmp_path, release.receipt(), {})
    day = days[20]
    single = sdk.get_price(IDS[0], start_date=f"{day} 09:31", end_date=f"{day} 09:33",
                           frequency="1m", fields=["open", "money"])
    assert single.index.strftime("%H:%M").tolist() == ["09:31", "09:32", "09:33"]
    assert single["money"].gt(0).all()
    multi = sdk.get_price(IDS, end_date=f"{day} 09:32", count=2,
                          frequency="1m", fields="close")
    assert multi.groupby("code").size().to_dict() == dict.fromkeys(IDS, 2)
    assert all(multi["time"].dt.strftime("%H:%M") == ["09:31", "09:31", "09:32", "09:32"])
    assert sdk.queries[-1]["returned_rows"] == 4
    sdk.close()
