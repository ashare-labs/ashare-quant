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
