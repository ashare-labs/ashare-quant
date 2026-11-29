import json
from datetime import datetime

from fastapi.testclient import TestClient

from ashare_quant.api import create_app
from ashare_quant.diagnostics.collection import read_status


def test_collection_status_new_and_stale_report(tmp_path, monkeypatch):
    report = tmp_path / "status.json"
    monkeypatch.setenv("ASHARE_COLLECTION_STATUS_PATH", str(report))
    with TestClient(create_app(str(tmp_path / "aq.sqlite"))) as client:
        response = client.get("/api/v1/collection-status")
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "COLLECTION_STATUS_WAITING"
        report.write_text(json.dumps({
            "schema": "ad-collection-status.v1",
            "generated_at": "2024-01-02T23:15:00+08:00",
            "fresh_until": "2024-01-02T23:30:00+08:00",
            "formal_release": {"id": 4, "sha256": "a" * 64}, "data": [], "jobs": [], "alerts": {},
            "extra_raw_path": "/private/report-path",
        }))
        assert not read_status(report, now=datetime.fromisoformat("2024-01-02T23:29:00+08:00")).stale
        response = client.get("/api/v1/collection-status")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["stale"] is True
        assert response.json()["formal_release"]["id"] == 4
        assert "/private/report-path" not in response.text
        report.write_text("{")
        response = client.get("/api/v1/collection-status")
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "COLLECTION_STATUS_UNAVAILABLE"
        assert str(report) not in response.text


def test_deployment_status_report_stays_available_when_market_cannot_start(tmp_path, monkeypatch):
    monkeypatch.delenv("ASHARE_COLLECTION_STATUS_PATH", raising=False)
    monkeypatch.setenv("ASHARE_DEPLOYMENT", str(tmp_path / "deployment.json"))
    (tmp_path / "deployment.json").write_text(json.dumps({
        "schema": "ashare-deployment.v1", "data_root": ".",
        "assets": {"market": {"kind": "market_release", "path": "offline", "role": "input"},
                   "out": {"kind": "store", "path": "out", "role": "output"}},
        "profiles": {"product": {"kind": "product", "market_release": {"asset": "market", "mode": "current"},
                                 "release_store_asset": "out", "control_db": "state/aq.sqlite",
                                 "paper_root": "state/paper", "collection_status_path": "status.json"}},
    }))
    (tmp_path / "status.json").write_text(json.dumps({
        "schema": "ad-collection-status.v1", "generated_at": "2024-01-02T23:15:00+08:00",
        "fresh_until": "2024-01-02T23:30:00+08:00", "formal_release": None,
        "data": [], "jobs": [], "alerts": {"formal:unavailable": "正式库不可读"},
    }))
    with TestClient(create_app()) as client:
        assert hasattr(client.app.state, "database_error")
        response = client.get("/api/v1/collection-status")
        assert response.status_code == 200
        assert response.json()["alerts"] == {"formal:unavailable": "正式库不可读"}
        (tmp_path / "status.json").unlink()
        missing = client.get("/api/v1/collection-status")
        assert missing.status_code == 503
        assert missing.json()["error"]["code"] == "COLLECTION_STATUS_WAITING"
