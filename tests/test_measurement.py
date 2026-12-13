import csv
import io
import json
import math
import random
import runpy
import sys
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from heater_monitor.app import create_app
from heater_monitor.measurement import TemperatureProcessor, fit_temperature
from heater_monitor.monitor import Monitor


def frame(seq=0, temperature=25.0, **changes):
    data = dict(seq=seq, sample_ticks_ms=1000 + seq * 1000, ticks_ms=1100 + seq * 1000,
                source_voltage_v=15.0, shunt_voltage_v=0.2, heater_voltage_v=14.8,
                current_a=2.0, current_squared_mean_a2=4.0, power_w=29.6,
                valid=True, quality_flags=[], temperature_c=temperature,
                temperature_valid=temperature is not None, temperature_age_ms=100,
                temperature_sample_ticks_ms=1000 + seq * 1000,
                temperature_sensor_id='probe-a')
    data.update(changes)
    return data


def process(processor, sample, continuous=True):
    processor.process(sample, continuous)
    return sample


def test_calibration_recovers_known_offset_and_gain():
    points = [dict(probe_c=t * 1.01 + .2, reference_c=t) for t in (20, 25, 30)]
    result = fit_temperature(points)
    assert result['gain'] * 27.47 + result['offset_c'] == pytest.approx(27)
    assert result['fit_rmse_c'] < 1e-12


@pytest.mark.parametrize('points', [
    [dict(probe_c=25, reference_c=25)],
    [dict(probe_c=25, reference_c=25)] * 2,
    [dict(probe_c=25, reference_c=20), dict(probe_c=24, reference_c=30)],
    [dict(probe_c=math.nan, reference_c=20), dict(probe_c=30, reference_c=30)],
])
def test_invalid_calibration_is_rejected(points):
    with pytest.raises(ValueError):
        fit_temperature(points)


def test_duplicate_temperature_frames_do_not_get_extra_weight():
    processor = TemperatureProcessor({}, 1 << 30)
    first = process(processor, frame())
    for seq in range(1, 10):
        duplicate = process(processor, frame(seq, temperature_sample_ticks_ms=1000))
        assert duplicate['temperature_fit_points'] == 1
        assert duplicate['temperature_new_sample'] is False
    assert first['temperature_new_sample'] is True
    second = process(processor, frame(10, temperature_sample_ticks_ms=2000))
    assert second['temperature_window_count'] == 2


def test_legacy_firmware_uses_age_to_identify_same_conversion():
    processor = TemperatureProcessor({}, 1 << 30)
    first = frame()
    first.pop('temperature_sample_ticks_ms')
    process(processor, first)
    duplicate = frame(1, temperature_age_ms=1100)
    duplicate.pop('temperature_sample_ticks_ms')
    process(processor, duplicate)
    assert duplicate['temperature_fit_points'] == 1
    assert duplicate['temperature_new_sample'] is False


def test_linear_ramp_has_no_moving_average_lag():
    processor = TemperatureProcessor({}, 1 << 30)
    for seq in range(15):
        sample = process(processor, frame(seq, 25 + seq * .0625))
        assert sample['temperature_estimate_c'] == pytest.approx(sample['temperature_c'])


def test_synthetic_noise_reduced_and_raw_values_preserved():
    processor = TemperatureProcessor({}, 1 << 30)
    rng = random.Random(20261122)
    raw_errors, fit_errors = [], []
    for seq in range(600):
        raw = 25 + rng.choice([-.0625, 0, .0625])
        sample = process(processor, frame(seq, raw))
        assert sample['temperature_raw_c'] == raw
        if seq >= 5:
            raw_errors.append((raw - 25) ** 2)
            fit_errors.append((sample['temperature_estimate_c'] - 25) ** 2)
    assert sum(fit_errors) < sum(raw_errors)


def test_no_fake_resolution_when_temperature_never_changes():
    processor = TemperatureProcessor({}, 1 << 30)
    for seq in range(20):
        sample = process(processor, frame(seq, 25.0625))
        assert sample['temperature_estimate_c'] == 25.0625


def test_step_and_invalid_temperature_reset_fit():
    processor = TemperatureProcessor({}, 1 << 30)
    for seq in range(5):
        process(processor, frame(seq))
    step = process(processor, frame(5, 24.0))
    assert step['temperature_estimate_c'] == 24
    assert step['temperature_fit_status'] == 'rapid_change'
    invalid = process(processor, frame(6, None))
    assert invalid['temperature_estimate_c'] is None
    recovered = process(processor, frame(7, 24.0))
    assert recovered['temperature_fit_points'] == 1


def test_temperature_tick_wrap_and_stream_break():
    processor = TemperatureProcessor({}, 1 << 30)
    process(processor, frame(0, temperature_sample_ticks_ms=(1 << 30) - 500))
    sample = process(processor, frame(1, temperature_sample_ticks_ms=500))
    assert sample['temperature_fit_points'] == 2
    sample = process(processor, frame(2), continuous=False)
    assert sample['temperature_fit_points'] == 1


def test_temperature_calibration_sensor_and_range_flags():
    settings = dict(temperature_points=[dict(probe_c=20.2, reference_c=20),
                                       dict(probe_c=30.2, reference_c=30)],
                    temperature_sensor_id='probe-a')
    processor = TemperatureProcessor(settings, 1 << 30)
    sample = process(processor, frame(0, 25.2))
    assert sample['temperature_calibrated_c'] == pytest.approx(25)
    sample = process(processor, frame(1, 35.2))
    assert sample['temperature_calibration_status'] == 'extrapolated'
    sample = process(processor, frame(2, 25.2, temperature_sensor_id='probe-b'))
    assert sample['temperature_calibration_status'] == 'sensor_mismatch'
    assert sample['temperature_calibrated_c'] == 25.2


def test_wire_loss_energy_history_and_csv_use_heater_values(tmp_path):
    monitor = Monitor(mode='manual', db_path=tmp_path / 'data.db')
    with TestClient(create_app(monitor)) as client:
        response = client.put('/api/measurement-settings', json=dict(wire_resistance_ohms=.3))
        assert response.status_code == 200
        monitor.ingest(json.dumps(frame()))
        record = client.post('/api/sessions', json={'name': '加热棒'}).json()
        for seq in (1, 2):
            monitor.ingest(json.dumps(frame(seq)))
        latest = client.get('/api/status').json()['latest']
        assert latest['heater_voltage_v'] == pytest.approx(14.2)
        assert latest['current_a'] == 2
        assert latest['power_w'] == pytest.approx(28.4)
        assert latest['device_power_w'] == 29.6
        assert latest['session_energy_j'] == pytest.approx(28.4)
        detail = client.get('/api/sessions/%d' % record['id']).json()
        assert detail['summary']['voltage']['mean'] == pytest.approx(14.2)
        exported = client.get('/api/sessions/%d/export.csv' % record['id'])
        rows = list(csv.DictReader(io.StringIO(exported.content.decode('utf-8-sig'))))
        assert float(rows[0]['heater_voltage_v']) == pytest.approx(14.2)
        assert json.loads(rows[0]['raw_json'])['heater_voltage_v'] == 14.8
        assert client.put('/api/measurement-settings', json={}).status_code == 409


def test_wire_correction_uses_mean_squared_current(tmp_path):
    monitor = Monitor(mode='manual', db_path=tmp_path / 'data.db')
    with TestClient(create_app(monitor)) as client:
        client.put('/api/measurement-settings', json=dict(wire_resistance_ohms=.3))
        monitor.ingest(json.dumps(frame(current_squared_mean_a2=5.0)))
        assert monitor.latest['power_w'] == pytest.approx(28.1)
        monitor.ingest(json.dumps(frame(1, current_squared_mean_a2=None)))
        assert monitor.latest['valid'] is False
        assert monitor.latest['power_w'] is None


def test_calibration_persistence_and_no_rebinding_to_replacement_probe(tmp_path):
    path = tmp_path / 'data.db'
    monitor = Monitor(mode='manual', db_path=path)
    settings = dict(wire_resistance_ohms=0, reference_name='参考温度计',
                    temperature_points=[dict(probe_c=20.2, reference_c=20),
                                        dict(probe_c=30.2, reference_c=30)])
    with TestClient(create_app(monitor)) as client:
        monitor.ingest(json.dumps(frame(0, 25.2)))
        assert client.put('/api/measurement-settings', json=settings).status_code == 200
        monitor.ingest(json.dumps(frame(1, 25.2)))
        assert monitor.latest['temperature_calibrated_c'] == pytest.approx(25)
        monitor.ingest(json.dumps(frame(2, 25.2, temperature_sensor_id='probe-b')))
        settings['wire_resistance_ohms'] = .3
        assert client.put('/api/measurement-settings', json=settings).status_code == 200
        assert monitor.settings['temperature_sensor_id'] == 'probe-a'
    reopened = Monitor(mode='manual', db_path=path)
    try:
        assert reopened.settings['wire_resistance_ohms'] == .3
        assert reopened.temperature.calibration['offset_c'] == pytest.approx(-.2)
    finally:
        reopened.close()


def test_existing_source_voltage_database_statistics_are_corrected_on_read(tmp_path):
    monitor = Monitor(mode='manual', db_path=tmp_path / 'data.db')
    with TestClient(create_app(monitor)) as client:
        monitor.ingest(json.dumps(frame()))
        record = client.post('/api/sessions', json={'name': '历史兼容'}).json()
        monitor.ingest(json.dumps(frame(1)))
        monitor.store.db.execute('UPDATE samples SET voltage=15')
        monitor.store.db.commit()
        detail = client.get('/api/sessions/%d' % record['id']).json()
        assert detail['summary']['voltage']['mean'] == 14.8


def test_firmware_calculation_and_15v_threshold(monkeypatch):
    machine = types.ModuleType('machine')
    machine.Pin = machine.SoftSPI = object
    for name in ('onewire', 'ds18x20'):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, 'machine', machine)
    path = Path(__file__).parents[1] / 'firmware_reference/current_main.py'
    firmware = runpy.run_path(str(path), run_name='firmware_test')
    voltage, current, power = firmware['calculate'](15, .2, .1)
    assert (voltage, current, power) == pytest.approx((14.8, 2, 29.6))
    assert 15 / firmware['DIVIDER_RATIO'] < firmware['ADC_MARGIN_LIMIT_V']
    assert firmware['TEMP_RESOLUTION_BITS'] == 12
    assert firmware['TempProbe'].CONV_MS >= 750
