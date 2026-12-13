import csv
import io
import json

import pytest
from fastapi.testclient import TestClient

from heater_monitor.app import create_app
from heater_monitor.dissolution import HeatingPulse, calibration_fit, heating_power
from heater_monitor.monitor import Monitor


def test_integral_interpolates_power_and_bounds_switch_timing():
    pulse = HeatingPulse()
    for t, power in enumerate([0.0, 2.0, 4.0, 0.0]):
        pulse.push(t, power, 2.0)
    assert (pulse.start, pulse.end) == (0.5, 2.5)
    assert pulse.energy == pytest.approx(6)
    assert pulse.energy_at(1.5) == pytest.approx(2.25)
    assert pulse.edge_bound == pytest.approx(3)


def test_continuous_heating_does_not_bridge_invalid_data():
    pulse = HeatingPulse()
    pulse.push(0, 0.0, 2)
    pulse.push(1, 3.0, 2)
    pulse.push(2, None, 2)
    with pytest.raises(ValueError):
        pulse.push(3, 3.0, 2)


def test_noisy_zero_power_does_not_hide_a_missing_shunt():
    reading = dict(valid=False, device_valid=True, current_a=-0.001, power_w=-0.001,
                   quality_flags=['NEGATIVE_POWER'])
    assert heating_power(reading) == 0
    reading['quality_flags'].append('MISSING_MEASUREMENT')
    assert heating_power(reading) is None


def test_linear_energy_fit_uses_fluctuating_power():
    data = [(i * 5, E, 25 + E / 500) for i, E in enumerate([0, 22, 63, 94, 131, 174, 202, 269])]
    result = calibration_fit(data, 0.0625)
    assert result['ready']
    assert result['k_j_per_k'] == pytest.approx(500)
    assert not calibration_fit([(t, E, 25) for t, E, _ in data], 0.0625)['ready']


class Experiment:
    def __init__(self, monitor, client, fixed_k_j_per_k=None):
        self.monitor = monitor
        self.client = client
        self.index = 0
        self.send(0, 25)
        dissolution = dict(solute='KCl', mass_g=2.5, molar_mass_g_mol=74.55)
        if fixed_k_j_per_k is not None:
            dissolution['fixed_k_j_per_k'] = fixed_k_j_per_k
        response = client.post('/api/sessions', json=dict(name='KCl', dissolution=dissolution))
        assert response.status_code == 200, response.text
        self.id = response.json()['id']

    def send(self, power, temperature, sensor='probe-a'):
        t = self.index * 1000
        current = power / 5
        self.monitor.ingest(json.dumps(dict(
            seq=self.index, sample_ticks_ms=t, ticks_ms=t, source_voltage_v=5 + current * 0.1,
            heater_voltage_v=5, shunt_voltage_v=current * 0.1, current_a=current,
            current_squared_mean_a2=current ** 2, power_w=power, valid=True,
            temperature_c=temperature, temperature_valid=True, temperature_age_ms=0,
            temperature_sample_ticks_ms=t, temperature_sensor_id=sensor)))
        self.index += 1

    def action(self, action, **extra):
        response = self.client.post(f'/api/sessions/{self.id}/dissolution', json={'action': action, **extra})
        assert response.status_code == 200, response.text

    def live(self):
        return self.client.get('/api/status').json()['dissolution']

    def compensate(self, tail):
        for _ in range(8):
            self.send(0, 25)
        self.action('arm_heating')
        for i in range(40):
            temperature = 24 + i / 39
            self.send(4.8, temperature)
        self.send(0, 25)
        for value in tail:
            self.send(0, value)

    def calibrate(self, seconds=65, tail=None):
        self.action('arm_calibration')
        for i in range(seconds):
            self.send(4.8, 25.3125 + 4.8 * i / 250)
        peak = 25.3125 + 4.8 * seconds / 250
        self.send(0, peak)
        if tail is None:
            # 10s afterheat settling: 6s plateau then 4s decline to trigger observed_decline
            tail = [peak] * 6 + [peak - 0.01 * k for k in range(1, 5)]
        for value in tail:
            self.send(0, value)


@pytest.fixture
def apparatus(tmp_path):
    monitor = Monitor(mode='manual', db_path=tmp_path / 'test.db')
    with TestClient(create_app(monitor)) as client:
        yield Experiment(monitor, client)


def test_end_to_end_calculates_and_exports_saved_result(apparatus):
    run = apparatus
    run.compensate([25.0625, 25.125, 25.1875, 25.1875, 25.1875, 25.125, 25.0625, 25])
    assert run.live()['phase'] == 'peak_ready'
    run.calibrate(seconds=12)
    assert run.live()['phase'] == 'peak_ready'
    assert run.live()['error']
    run.calibrate()
    live = run.live()
    assert live['phase'] == 'complete'
    result = live['result']
    assert result['k_j_per_k'] == pytest.approx(250)
    assert result['afterheat_j'] == pytest.approx(46.875)
    assert result['compensation_j'] == pytest.approx(192)
    assert result['dissolution_j'] == pytest.approx(145.125)
    assert result['molar_kj_mol'] == pytest.approx(4.3276275)
    assert run.client.post('/api/sessions/stop', json={}).status_code == 200
    detail = run.client.get(f'/api/sessions/{run.id}').json()
    assert detail['dissolution']['result'] == result
    response = run.client.get(f'/api/sessions/{run.id}/export.csv')
    rows = list(csv.DictReader(io.StringIO(response.content.decode('utf-8-sig'))))
    assert json.loads(rows[-1]['dissolution_summary_json'])['result'] == result
    assert any(row['dissolution_phase'] == 'afterheat' for row in rows)


def test_quantization_does_not_turn_an_unseen_peak_into_zero_heat(apparatus):
    run = apparatus
    run.compensate([25] * 22)
    assert run.live()['plateau_ready']
    run.action('confirm_peak')
    run.calibrate()
    result = run.live()['result']
    assert result['afterheat_j'] is None
    assert result['molar_kj_mol'] is None
    assert result['quality_flags'] == ['afterheat_unresolved']


def test_peak_is_invalid_if_the_probe_changes(apparatus):
    run = apparatus
    run.compensate([25.0625, 25.125])
    run.send(0, 25.125, sensor='probe-b')
    assert run.live()['phase'] == 'failed'
    assert run.live()['result'] is None


def test_calibrating_afterheat_manual_plateau_confirm(apparatus):
    run = apparatus
    run.compensate([25.0625, 25.125, 25.1875, 25.1875, 25.1875, 25.125, 25.0625, 25])
    assert run.live()['phase'] == 'peak_ready'
    peak = 25.3125 + 4.8 * 65 / 250
    run.calibrate(seconds=65, tail=[peak] * 12)
    live = run.live()
    assert live['phase'] == 'calibrating_afterheat'
    assert live['cal_plateau_ready'] is True
    run.action('confirm_cal_peak')
    live = run.live()
    assert live['phase'] == 'complete'
    assert live['result']['k_j_per_k'] == pytest.approx(250)


def test_multi_batch_addition_and_cumulative_enthalpy(apparatus):
    run = apparatus
    for _ in range(8):
        run.send(0, 25)
    run.action('arm_heating')
    for i in range(20):
        run.send(4.8, 24.5 + 0.5 * i / 19)
    # Batch 1 returns to baseline: trigger next_batch without turning off power
    assert run.live()['next_batch_ready'] is True
    run.action('next_batch', mass_g=1.5, expected_batch=1)
    assert run.live()['phase'] == 'heating'
    assert len(run.live()['batches']) == 2
    for i in range(15):
        run.send(4.8, 24.6 + 0.4 * i / 14)
    run.send(0, 25)
    for value in [25.0625, 25.125, 25.1875, 25.1875, 25.1875, 25.125, 25.0625, 25]:
        run.send(0, value)
    assert run.live()['phase'] == 'peak_ready'
    run.calibrate()
    live = run.live()
    assert live['phase'] == 'complete'
    batches = live['result']['batches']
    assert len(batches) == 2
    assert batches[0]['mass_g'] == pytest.approx(2.5)
    assert batches[1]['mass_g'] == pytest.approx(1.5)
    assert batches[1]['cum_mass_g'] == pytest.approx(4.0)
    # Continuous heating deducts Q_w once (on batch 1); batch 2 starts/ends at steady hot wire
    assert batches[0]['afterheat_j'] == pytest.approx(46.875)
    assert batches[1]['afterheat_j'] == pytest.approx(0.0)
    total_comp = batches[0]['compensation_j'] + batches[1]['compensation_j']
    assert live['result']['dissolution_j'] == pytest.approx(total_comp - 46.875)
    assert batches[1]['cum_molar_kj_mol'] is not None


def test_fixed_k_reuse_and_fresh_calibration_opt_in(tmp_path):
    monitor = Monitor(mode='manual', db_path=tmp_path / 'test.db')
    with TestClient(create_app(monitor)) as client:
        # 1. Run calibrated experiment and finish() to persist environment_k_j_per_k
        exp1 = Experiment(monitor, client)
        exp1.compensate([25.0625, 25.125, 25.1875, 25.1875, 25.1875, 25.125, 25.0625, 25])
        exp1.calibrate()
        assert client.post('/api/sessions/stop', json={}).status_code == 200
        status = client.get('/api/status').json()
        assert status['settings']['environment_k_j_per_k'] == pytest.approx(250.0)

        # 2. New run with fixed_k_j_per_k completes immediately at peak_ready
        exp2 = Experiment(monitor, client, fixed_k_j_per_k=250.0)
        exp2.compensate([25.0625, 25.125, 25.1875, 25.1875, 25.1875, 25.125, 25.0625, 25])
        live2 = exp2.live()
        assert live2['phase'] == 'complete'
        assert live2['result']['k_method'] == 'fixed_environment_k'
        assert live2['result']['k_j_per_k'] == pytest.approx(250.0)
        assert client.post('/api/sessions/stop', json={}).status_code == 200

        # 3. New run without fixed_k_j_per_k still requires fresh calibration (not silently overridden)
        exp3 = Experiment(monitor, client, fixed_k_j_per_k=None)
        exp3.compensate([25.0625, 25.125, 25.1875, 25.1875, 25.1875, 25.125, 25.0625, 25])
        assert exp3.live()['phase'] == 'peak_ready'


def test_demo_calibration_does_not_overwrite_real_settings(tmp_path):
    db_path = tmp_path / 'shared.db'
    monitor_real = Monitor(mode='manual', db_path=db_path)
    monitor_real.store.save_settings({
        'wire_resistance_ohms': 0.0, 'temperature_points': [], 'reference_name': '',
        'temperature_sensor_id': None, 'environment_k_j_per_k': 900.0,
        'environment_volume_ml': 200.0, 'environment_k_source': 'serial'
    })
    monitor_demo = Monitor(mode='demo', db_path=db_path)
    with TestClient(create_app(monitor_demo)) as client:
        exp = Experiment(monitor_demo, client)
        exp.compensate([25.0625, 25.125, 25.1875, 25.1875, 25.1875, 25.125, 25.0625, 25])
        exp.calibrate()
        assert client.post('/api/sessions/stop', json={}).status_code == 200
        assert client.get('/api/status').json()['settings']['environment_k_j_per_k'] == pytest.approx(900.0)


def test_cross_volume_fixed_k_requires_confirmation(tmp_path):
    monitor = Monitor(mode='manual', db_path=tmp_path / 'vol.db')
    monitor.store.save_settings({
        'wire_resistance_ohms': 0.0, 'temperature_points': [], 'reference_name': '',
        'temperature_sensor_id': None, 'environment_k_j_per_k': 250.0,
        'environment_volume_ml': 200.0, 'environment_k_source': 'serial'
    })
    monitor.settings = monitor.store.settings()
    with TestClient(create_app(monitor)) as client:
        exp = Experiment(monitor, client)
        client.post('/api/sessions/stop', json={})
        r_bad = client.post('/api/sessions', json=dict(
            name='500mL', dissolution=dict(
                solute='KCl', mass_g=2.5, molar_mass_g_mol=74.55,
                solvent_volume_ml=500.0, fixed_k_j_per_k=250.0)))
        assert r_bad.status_code == 409
        r_ok = client.post('/api/sessions', json=dict(
            name='500mL', dissolution=dict(
                solute='KCl', mass_g=2.5, molar_mass_g_mol=74.55,
                solvent_volume_ml=500.0, fixed_k_j_per_k=250.0, confirm_cross_volume=True)))
        assert r_ok.status_code == 200


def test_calibration_start_temp_ignores_stale_arm_temp_on_repeated_reading(apparatus):
    run = apparatus
    run.compensate([25.0625, 25.125, 25.1875, 25.1875, 25.1875, 25.125, 25.0625, 25])
    assert run.live()['phase'] == 'peak_ready'
    run.action('arm_calibration')
    # Wait 8 seconds while temperature drifts from 25.0 to 24.875
    for _ in range(8):
        run.send(0, 24.875)
    stale_temp_tick = (run.index - 1) * 1000
    # First power-on frame repeats the previous DS18B20 conversion timestamp (not a new sample)
    t = run.index * 1000
    current = 4.8 / 5.0
    run.monitor.ingest(json.dumps(dict(
        seq=run.index, sample_ticks_ms=t, ticks_ms=t, source_voltage_v=5 + current * 0.1,
        heater_voltage_v=5, shunt_voltage_v=current * 0.1, current_a=current,
        current_squared_mean_a2=current ** 2, power_w=4.8, valid=True,
        temperature_c=24.875, temperature_valid=True, temperature_age_ms=1000,
        temperature_sample_ticks_ms=stale_temp_tick, temperature_sensor_id='probe-a')))
    run.index += 1
    for i in range(1, 65):
        run.send(4.8, 24.875 + 4.8 * i / 250)
    peak = 24.875 + 4.8 * 65 / 250
    run.send(0, peak)
    for value in [peak] * 6 + [peak - 0.01 * k for k in range(1, 5)]:
        run.send(0, value)
    live = run.live()
    assert live['phase'] == 'complete'
    assert live['result']['cal_base_temp_c'] == pytest.approx(24.875)
    assert live['result']['k_j_per_k'] == pytest.approx(250.0)


def test_calibration_rejects_short_single_point_spike(apparatus):
    run = apparatus
    run.compensate([25.0625, 25.125, 25.1875, 25.1875, 25.1875, 25.125, 25.0625, 25])
    run.action('arm_calibration')
    run.send(4.8, 25.0)
    run.send(0, 25.25)
    for value in [25.25] * 6 + [25.20, 25.15, 25.10, 25.05]:
        run.send(0, value)
    live = run.live()
    assert live['phase'] == 'peak_ready'
    assert live['error']
    assert live['result'] is None


def test_invalid_batch_blocks_batch_and_cumulative_enthalpy(apparatus):
    run = apparatus
    for _ in range(8):
        run.send(0, 25)
    run.action('arm_heating')
    # Only 2 seconds of 4.8 W heating (9.6 J < Q_w = 46.875 J -> negative net heat!)
    run.send(4.8, 24.5)
    run.send(4.8, 25.0)
    run.action('next_batch', mass_g=1.5, expected_batch=1)
    for i in range(25):
        run.send(4.8, 24.5 + 0.5 * i / 24)
    run.send(0, 25)
    for value in [25.0625, 25.125, 25.1875, 25.1875, 25.1875, 25.125, 25.0625, 25]:
        run.send(0, value)
    run.calibrate()
    live = run.live()
    assert live['phase'] == 'complete'
    res = live['result']
    assert res['batches'][0]['valid'] is False
    assert res['batches'][0]['molar_kj_mol'] is None
    assert res['batches'][1]['cum_molar_kj_mol'] is None
    assert res['molar_kj_mol'] is None
    assert 'nonpositive_corrected_heat' in res['quality_flags']


def test_next_batch_requires_return_to_baseline_and_blocks_duplicate(apparatus):
    run = apparatus
    for _ in range(8):
        run.send(0, 25)
    run.action('arm_heating')
    for _ in range(5):
        run.send(4.8, 24.5)
    # Still at 24.5 C (not returned to baseline 25.0 C)
    assert run.live()['next_batch_ready'] is False
    r1 = run.client.post(f'/api/sessions/{run.id}/dissolution', json={'action': 'next_batch', 'mass_g': 1.5})
    assert r1.status_code == 409
    # Return to baseline
    run.send(4.8, 25.0)
    assert run.live()['next_batch_ready'] is True
    run.action('next_batch', mass_g=1.5, expected_batch=1)
    # Duplicate request on same frame / stale expected_batch must fail
    r_dup = run.client.post(f'/api/sessions/{run.id}/dissolution', json={'action': 'next_batch', 'mass_g': 1.5, 'expected_batch': 1})
    assert r_dup.status_code == 409
    r_dup2 = run.client.post(f'/api/sessions/{run.id}/dissolution', json={'action': 'next_batch', 'mass_g': 1.5})
    assert r_dup2.status_code == 409
