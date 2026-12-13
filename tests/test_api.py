"""Exercise recording boundaries through HTTP with a manual serial source."""

import csv
import io
import json

import pytest
from fastapi.testclient import TestClient

from heater_monitor.app import create_app
from heater_monitor.monitor import Monitor


def sample(seq=0, ticks=1000, power=3.0, valid=True, flags=None):
    return {
        "seq": seq, "sample_ticks_ms": ticks, "ticks_ms": ticks + 100,
        "window_ms": 200, "pairs": 4,
        "source_voltage_v": 5.0, "shunt_voltage_v": 0.06,
        "heater_voltage_v": 4.94, "current_a": 0.6,
        "power_w": power, "energy_j": 5000.0,
        "energy_wh": 5000.0 / 3600,
        "integrated_time_s": 1500.0, "missing_time_s": 0.0,
        "valid": valid, "quality_flags": flags or [],
    }


@pytest.fixture
def running(tmp_path):
    monitor = Monitor(mode="manual", db_path=tmp_path / "test.db")
    with TestClient(create_app(monitor)) as client:
        # The product only permits recording when live device data is available.
        # Subsequent test samples represent a new device run, not a duplicate.
        inject(monitor, seq=9999, ticks=0)
        yield monitor, client


def inject(monitor, **kwargs):
    monitor.ingest(json.dumps(sample(**kwargs)))


def start_record(client, name="清水加热验证"):
    response = client.post("/api/sessions", json={"name": name, "notes": "测试记录"})
    assert response.status_code == 200, response.text
    status = client.get("/api/status").json()
    return status["active"]["id"]


def detail(client, ident):
    response = client.get("/api/sessions/{}".format(ident))
    assert response.status_code == 200, response.text
    return response.json()


def test_live_frames_are_not_automatically_an_experiment(running):
    monitor, client = running
    inject(monitor)
    live = client.get("/api/live").json()
    assert live["status"]["latest"]["seq"] == 0
    assert live["status"]["active"] is None
    assert client.get("/api/sessions").json()["sessions"] == []


def test_recording_boundary_energy_csv_and_stop(running):
    monitor, client = running
    inject(monitor, seq=0, ticks=1000)
    ident = start_record(client)
    assert detail(client, ident)["summary"]["sample_count"] == 0
    inject(monitor, seq=1, ticks=1500, power=2.0)
    inject(monitor, seq=2, ticks=2000, power=4.0)
    result = detail(client, ident)
    assert result["summary"]["sample_count"] == 2
    assert result["summary"]["energy_j"] == pytest.approx(1.5)
    assert result["summary"]["integrated_time_s"] == pytest.approx(0.5)
    assert result["summary"]["power"]["mean"] == pytest.approx(3.0)
    assert result["samples"][0]["energy_j"] == 5000.0
    assert result["samples"][0]["session_energy_j"] == 0

    exported = client.get("/api/sessions/{}/export.csv".format(ident))
    assert exported.status_code == 200
    assert "text/csv" in exported.headers["content-type"]
    rows = list(csv.DictReader(io.StringIO(exported.content.decode("utf-8-sig"))))
    assert len(rows) == 2
    assert float(rows[-1]["power_w"]) == 4.0
    assert float(rows[-1]["session_energy_j"]) == pytest.approx(1.5)

    assert client.post("/api/sessions/stop", json={}).status_code == 200
    inject(monitor, seq=3, ticks=2500)
    assert detail(client, ident)["summary"]["sample_count"] == 2
    assert client.get("/api/status").json()["active"] is None


def test_dropped_frame_does_not_bridge_power_integral(running):
    monitor, client = running
    ident = start_record(client)
    inject(monitor, seq=0, ticks=1000)
    inject(monitor, seq=1, ticks=1500)
    inject(monitor, seq=3, ticks=2000)
    result = detail(client, ident)
    assert result["summary"]["energy_j"] == pytest.approx(1.5)
    assert result["summary"]["missing_time_s"] == pytest.approx(0.5)


def test_invalid_power_is_saved_but_not_integrated(running):
    monitor, client = running
    ident = start_record(client)
    inject(monitor, seq=0, ticks=1000)
    inject(monitor, seq=1, ticks=1500, valid=False, power=None,
           flags=["ADC_INPUT_NEAR_LIMIT"])
    inject(monitor, seq=2, ticks=2000)
    result = detail(client, ident)
    assert result["summary"]["sample_count"] == 3
    assert result["summary"]["invalid_count"] == 1
    assert result["summary"]["energy_j"] == 0
    assert result["summary"]["missing_time_s"] == pytest.approx(1.0)
    assert result["samples"][1]["power_w"] is None


def test_ready_and_sequence_restart_break_continuity(running):
    monitor, client = running
    ident = start_record(client)
    inject(monitor, seq=20, ticks=5000)
    inject(monitor, seq=21, ticks=5500)
    monitor.ingest(json.dumps({"event": "ready", "buffer_on": False, "shunt_ohms": 0.1}))
    inject(monitor, seq=0, ticks=1000)
    assert detail(client, ident)["summary"]["energy_j"] == pytest.approx(1.5)


def test_duplicate_sequence_not_recorded_twice(running):
    monitor, client = running
    ident = start_record(client)
    inject(monitor, seq=0, ticks=1000)
    inject(monitor, seq=0, ticks=1000)
    inject(monitor, seq=1, ticks=1500)
    result = detail(client, ident)
    assert result["summary"]["sample_count"] == 2
    assert result["summary"]["energy_j"] == pytest.approx(1.5)


def test_cannot_start_two_overlapping_records(running):
    _, client = running
    start_record(client)
    response = client.post("/api/sessions", json={"name": "重复开始", "notes": ""})
    assert response.status_code == 409


def test_unknown_record_returns_not_found(running):
    _, client = running
    assert client.get("/api/sessions/999999").status_code == 404
    assert client.get("/api/sessions/999999/export.csv").status_code == 404


def test_device_tick_wrap_preserves_elapsed_interval(running):
    monitor, client = running
    ident = start_record(client)
    inject(monitor, seq=0, ticks=monitor.ticks_period - 200)
    inject(monitor, seq=1, ticks=100)
    result = detail(client, ident)
    assert result["summary"]["energy_j"] == pytest.approx(0.9)
    assert result["summary"]["integrated_time_s"] == pytest.approx(0.3)
    assert result["summary"]["missing_time_s"] == 0


def test_cross_origin_write_blocked_same_origin_allowed(running):
    _, client = running
    data = {"name": "来源校验", "notes": ""}
    response = client.post("/api/sessions", json=data,
                           headers={"Origin": "https://unrelated.example"})
    assert response.status_code == 403
    assert client.get("/api/status").json()["active"] is None
    response = client.post("/api/sessions", json=data,
                           headers={"Origin": "http://testserver"})
    assert response.status_code == 200


def test_no_live_data_cannot_start_recording(tmp_path):
    monitor = Monitor(mode="manual", db_path=tmp_path / "unconnected.db")
    with TestClient(create_app(monitor)) as client:
        response = client.post("/api/sessions", json={"name": "空记录", "notes": ""})
        assert response.status_code == 409
