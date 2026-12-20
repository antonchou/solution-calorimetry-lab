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
    def __init__(self, monitor, client, solvent_volume_ml=None, **options):
        self.monitor = monitor
        self.client = client
        self.index = 0
        self.send(0, 25)
        dissolution = dict(solute='KCl', mass_g=2.5, molar_mass_g_mol=74.55)
        dissolution.update(options)
        if solvent_volume_ml is not None:
            dissolution['solvent_volume_ml'] = solvent_volume_ml
        response = client.post('/api/sessions', json=dict(name='KCl', dissolution=dissolution))
        assert response.status_code == 200, response.text
        self.id = response.json()['id']

    def send(self, power, temperature, sensor='probe-a', *, delay_ms=0, uncertain=False,
             power_ms=None, temp_ms=None):
        t = self.index * 1000 if power_ms is None else power_ms
        sample = t - delay_ms if temp_ms is None else temp_ms
        reported = max(t, sample)
        current = power / 5
        self.monitor.ingest(json.dumps(dict(
            seq=self.index, sample_ticks_ms=t, ticks_ms=reported, source_voltage_v=5 + current * 0.1,
            heater_voltage_v=5, shunt_voltage_v=current * 0.1, current_a=current,
            current_squared_mean_a2=current ** 2, power_w=power, valid=not uncertain,
            quality_flags=['CURRENT_CHANGED_DURING_FRAME'] if uncertain else [],
            temperature_c=temperature, temperature_valid=temperature is not None,
            temperature_age_ms=reported - sample,
            temperature_sample_ticks_ms=sample, temperature_sensor_id=sensor)))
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
    assert live['result']['switch_energy_bound_j'] == pytest.approx(4.8)
    assert batches[1]['cum_molar_kj_mol'] is not None



def test_live_k_updates_during_calibration_and_no_global_persistence(tmp_path):
    monitor = Monitor(mode='manual', db_path=tmp_path / 'livek.db')
    with TestClient(create_app(monitor)) as client:
        exp = Experiment(monitor, client, solvent_volume_ml=150.0)
        exp.compensate([25.0625, 25.125, 25.1875, 25.1875, 25.1875, 25.125, 25.0625, 25])
        assert exp.live()['solvent_volume_ml'] == pytest.approx(150.0)
        exp.action('arm_calibration')
        for i in range(30):
            exp.send(4.8, 25.3125 + 4.8 * i / 250)
        mid_live = exp.live()
        assert mid_live['phase'] == 'calibrating'
        assert mid_live['cal_live_k_j_per_k'] is not None
        assert mid_live['cal_live_k_j_per_k'] > 0
        for i in range(30, 65):
            exp.send(4.8, 25.3125 + 4.8 * i / 250)
        peak = 25.3125 + 4.8 * 65 / 250
        exp.send(0, peak)
        for value in [peak] * 6 + [peak - 0.01 * k for k in range(1, 5)]:
            exp.send(0, value)
        done = exp.live()
        assert done['phase'] == 'complete'
        assert done['result']['k_j_per_k'] == pytest.approx(250.0)
        assert client.post('/api/sessions/stop', json={}).status_code == 200
        # No global K persistence: each experiment measures its own environment K
        settings = client.get('/api/status').json()['settings']
        assert 'environment_k_j_per_k' not in settings

        # Leaving solvent_volume_ml blank stores None instead of forcing 200 mL
        exp2 = Experiment(monitor, client, solvent_volume_ml=None)
        assert exp2.live()['solvent_volume_ml'] is None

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


def test_p01_calibration_boundary_picks_nearest_pre_sample_without_overwrite(apparatus):
    run = apparatus
    run.compensate([25.0625, 25.125, 25.1875, 25.1875, 25.1875, 25.125, 25.0625, 25])
    run.action('arm_calibration')
    # Pre-power-on frame: sample at +0.1s -> 57.1s (distance 0.4s from 57.5s)
    t_off = run.index * 1000
    run.monitor.ingest(json.dumps(dict(
        seq=run.index, sample_ticks_ms=t_off, ticks_ms=t_off, source_voltage_v=5.0,
        heater_voltage_v=5.0, shunt_voltage_v=0.0, current_a=0.0,
        current_squared_mean_a2=0.0, power_w=0.0, valid=True,
        temperature_c=25.0, temperature_valid=True, temperature_age_ms=0,
        temperature_sample_ticks_ms=t_off + 100, temperature_sensor_id='probe-a')))
    run.index += 1
    # First power-on frame: sample at +0.1s -> 58.1s (distance 0.6s from 57.5s)
    t_on = run.index * 1000
    current = 4.8 / 5.0
    run.monitor.ingest(json.dumps(dict(
        seq=run.index, sample_ticks_ms=t_on, ticks_ms=t_on, source_voltage_v=5 + current * 0.1,
        heater_voltage_v=5.0, shunt_voltage_v=current * 0.1, current_a=current,
        current_squared_mean_a2=current ** 2, power_w=4.8, valid=True,
        temperature_c=25.0625, temperature_valid=True, temperature_age_ms=0,
        temperature_sample_ticks_ms=t_on + 100, temperature_sensor_id='probe-a')))
    run.index += 1
    for i in range(1, 65):
        run.send(4.8, 25.0 + 4.8 * i / 250)
    peak = 25.0 + 4.8 * 65 / 250
    run.send(0, peak)
    for value in [peak] * 6 + [peak - 0.01 * k for k in range(1, 5)]:
        run.send(0, value)
    live = run.live()
    assert live['phase'] == 'complete'
    assert live['result']['cal_base_temp_c'] == pytest.approx(25.0)
    assert live['result']['k_j_per_k'] == pytest.approx(250.0)


def test_p02_compensation_temperature_gap_blocks_quantitative_result(apparatus):
    run = apparatus
    for _ in range(8):
        run.send(0, 25)
    run.action('arm_heating')
    run.send(4.8, 24.0)
    # 37 consecutive invalid temperature frames out of 40
    for _ in range(37):
        t = run.index * 1000
        current = 4.8 / 5.0
        run.monitor.ingest(json.dumps(dict(
            seq=run.index, sample_ticks_ms=t, ticks_ms=t, source_voltage_v=5 + current * 0.1,
            heater_voltage_v=5.0, shunt_voltage_v=current * 0.1, current_a=current,
            current_squared_mean_a2=current ** 2, power_w=4.8, valid=True,
            temperature_c=None, temperature_valid=False, temperature_sensor_id='probe-a')))
        run.index += 1
    run.send(4.8, 24.9)
    run.send(4.8, 25.0)
    run.send(0, 25.0)
    for value in [25.0625, 25.125, 25.1875, 25.1875, 25.1875, 25.125, 25.0625, 25]:
        run.send(0, value)
    run.calibrate()
    live = run.live()
    assert live['phase'] == 'complete'
    assert 'temperature_gap_during_compensation' in live['result']['quality_flags']
    assert live['result']['molar_kj_mol'] is None
    assert live['result']['dissolution_j'] is None


def test_p03_isolated_afterheat_spike_pauses_auto_settlement_and_blocks_result(apparatus):
    run = apparatus
    run.compensate([25.0625, 25.125, 25.4375, 25.125, 25.125] + [25.0625] * 9)
    live = run.live()
    # Must pause auto-settlement in afterheat rather than auto-advancing to peak_ready
    assert live['phase'] == 'afterheat'
    assert live['error']
    assert live['plateau_ready'] is True
    run.action('confirm_peak')
    run.calibrate()
    done = run.live()
    assert done['phase'] == 'complete'
    assert 'isolated_peak_spike' in done['result']['quality_flags']
    assert done['result']['molar_kj_mol'] is None
    assert done['result']['dissolution_j'] is None


NORMAL_TAIL = [25.0625, 25.125, 25.1875, 25.1875, 25.1875, 25.125, 25.0625, 25]


def test_delayed_pre_on_sample_updates_calibration_origin_and_event(apparatus):
    run = apparatus
    run.compensate(NORMAL_TAIL)
    run.action('arm_calibration')
    run.send(4.8, 25.0, delay_ms=900)
    run.send(4.8, 25.0625, delay_ms=1550)
    run.send(4.8, 25.125, delay_ms=1800)
    live = run.live()
    assert live['cal_base_temp_c'] == pytest.approx(25.0625)
    assert live['cal_base_age_s'] == pytest.approx(0.05)
    assert live['events'][-1]['kind'] == 'cal_on'
    assert live['events'][-1]['temp_c'] == pytest.approx(25.0625)
    for i in range(3, 65):
        run.send(4.8, 25.0625 + 4.8 * i / 250)
    peak = 25.0625 + 4.8 * 65 / 250
    for value in [peak] * 7 + [peak - 0.01] * 4:
        run.send(0, value)
    assert run.live()['result']['k_j_per_k'] == pytest.approx(250)


@pytest.mark.parametrize('spike_at', [20, 65, 69])
def test_only_valid_post_off_peak_can_settle_calibration(apparatus, spike_at):
    run = apparatus
    run.compensate(NORMAL_TAIL)
    run.action('arm_calibration')
    for i in range(65):
        run.send(4.8, 30 if i == spike_at else 25 + 4.8 * i / 250)
    peak = 25 + 4.8 * 65 / 250
    for i, value in enumerate([peak] * 7 + [peak - 0.01] * 6, start=65):
        run.send(0, 30 if i == spike_at else value)
    live = run.live()
    if spike_at >= 65:
        assert live['phase'] == 'peak_ready'
        assert '尖峰' in live['error']
        assert live['result'] is None
        assert live['cal_live_k_j_per_k'] is None
        assert run.client.post(f'/api/sessions/{run.id}/dissolution',
                               json={'action': 'confirm_cal_peak'}).status_code == 409
        run.calibrate()
        live = run.live()
    assert live['phase'] == 'complete'
    assert live['result']['k_j_per_k'] == pytest.approx(250)
    assert live['cal_peak_temp_c'] == pytest.approx(live['result']['cal_base_temp_c'] + 1.248)


def test_first_afterheat_point_can_be_an_isolated_peak(apparatus):
    run = apparatus
    for _ in range(8):
        run.send(0, 25)
    run.action('arm_heating')
    for i in range(40):
        run.send(4.8, 24 + i / 39)
    run.send(0, 25.5)
    for _ in range(14):
        run.send(0, 25.0625)
    assert run.live()['phase'] == 'afterheat'
    assert run.live()['plateau_ready']
    run.action('confirm_peak')
    run.calibrate()
    result = run.live()['result']
    assert 'isolated_peak_spike' in result['quality_flags']
    assert result['afterheat_j'] is None
    assert result['dissolution_j'] is None
    assert run.client.post('/api/sessions/stop', json={}).status_code == 200
    response = run.client.get(f'/api/sessions/{run.id}/export.csv')
    rows = list(csv.DictReader(io.StringIO(response.content.decode('utf-8-sig'))))
    assert json.loads(rows[-1]['dissolution_summary_json'])['result'] == result
    assert any(json.loads(row['raw_json'])['temperature_c'] == 25.5 for row in rows)


@pytest.mark.parametrize('temperatures, valid', [
    ([None, None, None, 25], False),
    ([24.5, None, None, None, 25], False),
    ([24.5, None, None, 25], True),
    ([24.5] * 10 + [None] * 6 + [25], True),
    ([24.5] * 10 + [None] * 7 + [25], False),
])
def test_compensation_coverage_counts_only_heating_frames(apparatus, temperatures, valid):
    run = apparatus
    for _ in range(8):
        run.send(0, 25)
    run.action('arm_heating')
    run.send(0, 24.5)
    for value in temperatures:
        run.send(4.8, value)
    run.send(0, 25)
    for value in [25.0625] * 5 + [25] * 4:
        run.send(0, value)
    run.calibrate()
    live = run.live()
    result = live['result']
    assert ('temperature_gap_during_compensation' not in result['quality_flags']) == valid
    assert (result['molar_kj_mol'] is not None) == valid
    assert live['batches'][0]['temp_total_frames'] == len(temperatures)


def start_compensation(run):
    for _ in range(8):
        run.send(0, 25)
    run.action('arm_heating')


@pytest.mark.parametrize('delay_ms', [0, 500])
def test_drop_at_or_after_cutoff_cannot_validate_dissolution(apparatus, delay_ms):
    run = apparatus
    start_compensation(run)
    for _ in range(40):
        run.send(4.8, 25)
    run.send(0, 24.875, delay_ms=delay_ms)
    for value in NORMAL_TAIL:
        run.send(0, value)
    run.calibrate()
    live = run.live()
    assert live['minimum_c'] == live['batches'][0]['minimum_c'] == 25
    assert live['cutoff_temperature_c'] == 25
    result = live['result']
    assert 'dissolution_drop_unresolved' in result['quality_flags']
    assert result['molar_kj_mol'] is None
    assert result['batches'][0]['dissolution_j'] is None


@pytest.mark.parametrize('delay_frames', [0, 1])
def test_pre_cutoff_minimum_can_arrive_after_switch_off(apparatus, delay_frames):
    run = apparatus
    start_compensation(run)
    for _ in range(10):
        run.send(4.8, 25)
    if delay_frames:
        run.send(0, 25, delay_ms=1000)  # repeat the last conversion
    run.send(0, 24.75, delay_ms=750 + 1000 * delay_frames)
    live = run.live()
    assert live['minimum_c'] == live['batches'][0]['minimum_c'] == 24.75
    assert live['peak_c'] is None


@pytest.mark.parametrize('where, abnormal', [
    ('post', 24.5), ('post', 25.5), ('pre', 24.5), ('pre', 25.5), ('post', None),
])
def test_isolated_calibration_origin_requires_fresh_calibration(apparatus, where, abnormal):
    run = apparatus
    run.compensate(NORMAL_TAIL)
    run.action('arm_calibration')
    run.send(0, 25)
    run.send(0, abnormal if where == 'pre' else 25)
    for i in range(65):
        value = 25 + i * 1.25 / 65
        if i == 0 and where == 'post' and abnormal is not None:
            value = abnormal
        # Move the first on reading away from the midpoint to select the pre reading.
        if where == 'pre' and i == 0:
            run.send(4.8, 25, delay_ms=1000)
        else:
            run.send(4.8, value)
    for value in [26.25] * 7 + [26.24] * 4:
        run.send(0, value)
    live = run.live()
    if abnormal is None:
        assert live['result']['k_j_per_k'] == pytest.approx(249.6)
        return
    assert live['phase'] == 'peak_ready'
    assert '起温' in live['error']
    assert live['cal_live_k_j_per_k'] is None
    assert live['result'] is None
    assert run.client.post(f'/api/sessions/{run.id}/dissolution',
                           json={'action': 'confirm_cal_peak'}).status_code == 409
    run.calibrate()
    assert run.live()['result']['k_j_per_k'] == pytest.approx(250)


def calibrated_run(run, gain=0.98):
    assert run.client.post('/api/sessions/stop', json={}).status_code == 200
    points = [dict(probe_c=x, reference_c=x * gain) for x in (20, 30)]
    response = run.client.put('/api/measurement-settings', json=dict(
        temperature_points=points, reference_name='reference', wire_resistance_ohms=0))
    assert response.status_code == 200
    return Experiment(run.monitor, run.client)


@pytest.mark.parametrize('gain', [0.98, 1.02])
def test_calibrated_temperature_thresholds_and_energy_per_step(apparatus, gain):
    run = calibrated_run(apparatus, gain)
    start_compensation(run)
    run.send(4.8, 24.875)
    for _ in range(39):
        run.send(4.8, 25)
    assert run.live()['next_batch_ready']
    assert run.live()['temperature_step_c'] == pytest.approx(0.0625 * gain)
    # A peak exactly two steps above both neighbours retains the strict spike rule.
    for value in [25, 25.125] + [25] * 9:
        run.send(0, value)
    assert run.live()['phase'] == 'peak_ready'
    run.action('arm_calibration')
    for i in range(25):
        run.send(4.8, 25 + i * 0.375 / 25)
    for value in [25.375] * 7 + [25.3125] * 4:
        run.send(0, value)
    result = run.live()['result']
    assert result['quality_flags'] == []
    assert result['k_j_per_k'] == pytest.approx(120 / (0.375 * gain))
    assert result['energy_per_temperature_step_j'] == pytest.approx(20)
    assert result['dissolution_j'] == pytest.approx(152)


def test_sensor_change_during_baseline_reverts_to_raw_step(apparatus):
    run = calibrated_run(apparatus)
    run.send(0, 25)
    assert run.live()['temperature_step_c'] == pytest.approx(0.06125)
    for _ in range(8):
        run.send(0, 25, sensor='probe-b')
    run.action('arm_heating')
    assert run.live()['temperature_step_c'] == pytest.approx(0.0625)
    assert run.live()['baseline_c'] == pytest.approx(25)


def test_unknown_power_frame_at_cutoff_does_not_supply_a_drop(apparatus):
    run = apparatus
    start_compensation(run)
    for _ in range(10):
        run.send(4.8, 25)
    run.send(0.15, 24.875)  # 0.03 A, midway between last on and first off
    run.send(0, 25)
    live = run.live()
    assert live['phase'] == 'afterheat'
    assert live['minimum_c'] == live['batches'][0]['minimum_c'] == 25


def test_drop_before_power_on_is_still_valid(apparatus):
    run = apparatus
    start_compensation(run)
    run.send(0, 24.75)
    for _ in range(40):
        run.send(4.8, 25)
    run.send(0, 25)
    for value in NORMAL_TAIL:
        run.send(0, value)
    run.calibrate()
    assert run.live()['result']['dissolution_j'] == pytest.approx(145.125)


def test_previous_batch_delayed_conversion_does_not_validate_next_batch(apparatus):
    run = apparatus
    start_compensation(run)
    run.send(4.8, 24.75)
    for _ in range(14):
        run.send(4.8, 25)
    run.send(4.8, 25, delay_ms=1000)
    run.action('next_batch', mass_g=1.5, expected_batch=1)
    run.send(4.8, 24.75, delay_ms=1500)
    run.send(4.8, 25)
    assert run.live()['current_batch']['minimum_c'] == 25
    assert not run.live()['next_batch_ready']


@pytest.mark.parametrize('uncertain, spike_ms', [
    (False, None), (False, 122953), (True, None), (True, 122150), (True, 122953),
])
def test_async_calibration_cutoff(apparatus, uncertain, spike_ms):
    run = apparatus
    run.compensate(NORMAL_TAIL)
    run.action('arm_calibration')
    # The first recording frame is at device tick 1000 ms. The power
    # sample is taken before the frame is sent, so the conversion may lead it.
    for t in range(57000, 135000, 350):
        stamp = 122150 + ((t + 50 - 122150) // 803) * 803
        value = 25 + max(0, min(1.25, (stamp - 57107) * 1.25 / 65043))
        if stamp >= 128000:
            value = 26.1875
        if stamp == spike_ms:
            value = 30
        run.send(4.8 if t < 122100 else 0, value, power_ms=t + 1000, temp_ms=stamp + 1000,
                 uncertain=uncertain and t == 122100)
        if t == 122450 and uncertain:
            assert not run.monitor.latest['temperature_new_sample']
            assert run.live()['calibration_stop_s'] == pytest.approx(122.100)
    live = run.live()
    if spike_ms is not None:
        assert live['phase'] == 'peak_ready'
        assert '尖峰' in live['error']
        assert live['result'] is None
        assert live['cal_live_k_j_per_k'] is None
    else:
        assert live['phase'] == 'complete'
        assert live['result']['quality_flags'] == []
        if uncertain:
            assert live['result']['k_j_per_k'] == pytest.approx(251.904)
            assert live['result']['cal_total_j'] == pytest.approx(314.88)
    times = [t for t, _ in run.monitor.dissolution.cal_after_temps]
    assert times[0] == pytest.approx(122.150)
    assert len(times) == len(set(times))


@pytest.mark.parametrize('edge, next_temp', [(26.3125, 26.25), (30, 26.25), (26.25, 30), (26.25, 26.25)])
def test_calibration_reading_exactly_at_uncertain_cutoff(apparatus, edge, next_temp):
    run = apparatus
    run.compensate(NORMAL_TAIL)
    run.action('arm_calibration')
    for i in range(65):
        run.send(4.8, 25 + i * 1.25 / 64)
    run.send(0, edge, uncertain=True)
    run.send(0, next_temp)
    state = run.monitor.dissolution
    for value in [26.25] * 5 + [26.1875] * 5:
        run.send(0, value)
    live = run.live()
    if 30 in (edge, next_temp):
        assert live['phase'] == 'peak_ready'
        assert '尖峰' in live['error']
        assert live['result'] is None
        run.calibrate()
        assert run.live()['result']['k_j_per_k'] == pytest.approx(250)
    else:
        assert live['result']['cal_total_j'] == pytest.approx(314.4)
        assert live['result']['k_j_per_k'] == pytest.approx(314.4 / (edge - 25))
        assert state.cal_temp_samples == 65
        assert state.cal_before_off == pytest.approx(26.25)
        assert list(state.cal_after_temps)[:2] == [(122, edge), (123, next_temp)]


def test_multiple_pending_conversions_are_split_once_at_calibration_cutoff(apparatus):
    run = apparatus
    run.compensate(NORMAL_TAIL)
    run.action('arm_calibration')
    for i in range(65):
        run.send(4.8, 25 + i * 1.25 / 64)
    state = run.monitor.dissolution
    preview = state.live_k()
    # Last on at 121 s, first off at 123 s. Only 121.6 s is still heating.
    for tick, value in [(121600, 26.1875), (122000, 26.3125), (122500, 26.25)]:
        run.send(0, value, uncertain=True, power_ms=tick + 1000)
    assert state.cal_temp_samples == 65
    assert state.live_k() == preview
    run.send(0, 26.25, power_ms=124000)
    assert state.cal_temp_samples == 66
    assert state.cal_before_off == state.cal_off_event['temp_c'] == 26.1875
    assert [p[0] for p in state.cal_after_temps] == pytest.approx([122, 122.5, 123])
    assert state.cal_peak_temp == 26.3125
    assert not state.pending_temps


def test_late_pre_cutoff_conversion_becomes_left_neighbour(apparatus):
    run = apparatus
    run.compensate(NORMAL_TAIL)
    run.action('arm_calibration')
    for i in range(65):
        run.send(4.8, 25 + i * 1.25 / 64)
    run.send(0, 26.25, delay_ms=1000)  # duplicate, inferred off at 121.5 s
    run.send(0, 26.1875, delay_ms=1750)  # 121.25 s, received after power-off
    state = run.monitor.dissolution
    assert state.cal_temp_samples == 66
    assert state.cal_before_off == state.cal_off_event['temp_c'] == 26.1875
    assert not state.cal_after_temps
    run.send(0, 30)
    run.send(0, 26.25)
    assert state.phase == 'peak_ready'
    assert state.result is None


def test_calibration_power_gap_discards_pending_points_before_retry(apparatus):
    run = apparatus
    run.compensate(NORMAL_TAIL)
    run.action('arm_calibration')
    for i in range(30):
        run.send(4.8, 25 + i / 50)
    for _ in range(4):
        run.send(0, 30, uncertain=True)
    run.send(0, 25.3125)
    state = run.monitor.dissolution
    assert state.phase == 'peak_ready'
    assert state.result is None
    assert not state.pending_temps
    run.calibrate()
    assert state.result['k_j_per_k'] == pytest.approx(250)
    assert state.cal_temp_samples == 65
