"""Exercise the public session API and the real demo loop with a virtual clock."""
import csv
import io

import pytest
from fastapi.testclient import TestClient

from heater_monitor.app import create_app
from heater_monitor.monitor import Monitor
from test_dissolution import Experiment


TAIL = [25.0625, 25.125, 25.1875, 25.1875, 25.1875, 25.125, 25.0625, 25]


@pytest.fixture
def start(tmp_path):
    monitor = Monitor(mode='manual', db_path=tmp_path / 'planned.db')
    with TestClient(create_app(monitor)) as client:
        def begin(plan=(2.5,), baseline=25, **options):
            return Experiment(monitor, client, baseline_c=baseline,
                              batch_masses_g=list(plan), **options)
        yield begin


def switch_on(run, temp=25):
    run.send(0, temp)
    assert run.live()['power_on_ready']
    run.send(4.8, temp)
    assert run.live()['pending_addition'] == 1
    run.action('confirm_addition', expected_batch=1)


def return_to_base(run, value=25):
    for _ in range(18):
        run.send(4.8, 24.5)
    run.send(4.8, 24.9375)
    run.send(4.8, value)


def switch_off(run):
    run.send(0, 25)
    for temp in TAIL:
        run.send(0, temp)
    assert run.live()['phase'] == 'peak_ready'


def test_continuous_energy_and_saved_rows(start):
    run = start((2.5, 1.5), solvent_volume_ml=315)
    assert run.live()['phase'] == 'await_heating'
    assert not run.live()['power_on_ready']
    switch_on(run)
    return_to_base(run, 25.0625)
    first = run.live()['current_batch']
    assert first['return_time_s'] == pytest.approx(20)
    assert first['compensation_j'] == pytest.approx(96)
    for _ in range(2):
        run.send(4.8, 25.0625)
    assert run.live()['current_batch']['compensation_j'] == first['compensation_j']
    assert run.live()['pending_addition'] == 2
    run.action('confirm_addition', expected_batch=2)
    return_to_base(run)
    assert run.live()['cutoff_ready']
    switch_off(run)
    assert run.live()['result'] is None
    run.calibrate()
    data = run.live()
    assert data['phase'] == 'complete'
    assert [e['kind'] for e in data['events']].count('heat_on') == 1
    result = data['result']
    assert not result['quality_flags']
    assert result['solvent_volume_ml'] == 315
    assert result['k_j_per_k'] == pytest.approx(250)
    assert result['total_input_j'] == pytest.approx(43 * 4.8)
    assert result['cutoff_delay_s'] == pytest.approx(0.5)
    assert result['cutoff_delay_j'] == pytest.approx(2.4)
    assert result['afterheat_j'] == pytest.approx(46.875 - 2.4)
    assert result['dissolution_j'] == pytest.approx(43 * 4.8 - 46.875)
    a, b = result['batches']
    assert a['cum_dissolution_j'] == pytest.approx(96 - 46.875 + 2.4)
    assert b['addition_delay_s'] == pytest.approx(2.5)
    assert b['addition_delay_j'] == pytest.approx(12)
    assert b['dissolution_j'] == pytest.approx(22.5 * 4.8)
    assert b['cum_molar_kj_mol'] == pytest.approx((43 * 4.8 - 46.875) * 74.55 / 4000)
    assert result['molar_kj_mol'] == b['cum_molar_kj_mol']
    run.client.post('/api/sessions/stop', json={}).raise_for_status()
    saved = run.client.get(f'/api/sessions/{run.id}').json()['dissolution']
    assert saved['result'] == result
    csv_data = run.client.get(f'/api/sessions/{run.id}/batches.csv')
    rows = list(csv.DictReader(io.StringIO(csv_data.content.decode('utf-8-sig'))))
    assert len(rows) == 2
    assert float(rows[1]['cum_mass_g']) == 4
    assert float(rows[1]['cum_dissolution_j']) == b['cum_dissolution_j']
    assert rows[0]['quality_flags'] == ''


def test_confirmation_and_real_drop_required(start):
    run = start((2.5, 1.5), baseline=25.03)
    run.send(0, 25)
    run.send(4.8, 24.5)
    run.send(4.8, 25.0625)
    assert run.live()['pending_addition'] == 1
    run.action('confirm_addition', expected_batch=1)
    for options in [{}, dict(expected_batch=2), dict(expected_batch=1)]:
        assert run.client.post(f'/api/sessions/{run.id}/dissolution',
                               json=dict(action='confirm_addition', **options)).status_code == 409
    run.send(4.8, 25.0)
    run.send(4.8, 25.0625)
    assert run.live()['pending_addition'] is None
    run.send(4.8, 24.5)
    run.send(4.8, 25.0625)
    assert run.live()['pending_addition'] == 2
    run.send(0, 25)
    assert run.live()['phase'] == 'failed'


def test_cooling_already_visible_at_confirmation(start):
    run = start((2.5, 1.5))
    run.send(0, 25)
    run.send(4.8, 25)
    for i in (1, 2):
        run.send(4.8, 24.5)
        run.action('confirm_addition', expected_batch=i)
        for _ in range(20):
            run.send(4.8, 24.9375)
        run.send(4.8, 25)
        assert run.live()['current_batch']['completed']
    switch_off(run)
    run.calibrate()
    assert not run.live()['result']['quality_flags']


def test_delayed_confirmation_does_not_hide_overshoot(start):
    run = start()
    run.send(0, 25)
    run.send(4.8, 25)
    run.send(4.8, 25.25)
    run.send(4.8, 24.5)
    run.action('confirm_addition', expected_batch=1)
    return_to_base(run)
    switch_off(run)
    run.calibrate()
    assert 'addition_overshoot' in run.live()['result']['quality_flags']
    assert run.live()['result']['dissolution_j'] is None


def test_power_integrated_to_sensor_timestamp_not_arrival(start):
    run = start()
    switch_on(run)
    run.send(2.0, 24.5)
    run.send(4.0, 24.9375)
    run.send(8.0, 25.0625, delay_ms=500)
    b = run.live()['current_batch']
    # Halfway between conversions 3.00 and 3.50, power ramps from 4 to 5 W.
    assert b['return_time_s'] == pytest.approx(3.25 - 0.5)
    assert b['cum_compensation_j'] == pytest.approx(2.4 + 3.4 + 3 + 0.25 * 4.5)


def test_no_preheat_or_automatic_baseline_shift(start):
    run = start(baseline=24.8)
    assert run.live()['baseline_c'] == 24.8
    switch_on(run, 25)
    assert run.live()['initial_temperature_c'] == 25
    assert run.live()['baseline_c'] == 24.8
    return_to_base(run)
    switch_off(run)
    run.calibrate()
    assert 'initial_temperature_mismatch' in run.live()['result']['quality_flags']
    assert run.live()['result']['dissolution_j'] is None


def test_after_cutoff_cannot_complete_a_return(start):
    run = start()
    switch_on(run)
    for _ in range(20):
        run.send(4.8, 24.9375)
    switch_off(run)
    run.calibrate()
    result = run.live()['result']
    assert 'return_not_recorded' in result['quality_flags']
    assert result['molar_kj_mol'] is None
    assert result['batches'][0]['return_time_s'] is None


def test_unplanned_heating_without_off_sample_rejected(start):
    run = start()
    run.send(4.8, 25)
    assert run.live()['phase'] == 'failed'


def test_late_power_cutoff_withholds_quantitative_result(start):
    run = start()
    switch_on(run)
    return_to_base(run)
    for _ in range(12):
        run.send(4.8, 25)
    switch_off(run)
    run.calibrate()
    result = run.live()['result']
    assert 'cutoff_delay_excessive' in result['quality_flags']
    assert result['molar_kj_mol'] is None


def test_stale_and_discontinuous_temperature(start):
    run = start()
    switch_on(run)
    run.send(4.8, 24.5)
    for _ in range(4):
        run.send(4.8, None)
    run.send(4.8, 25)
    assert run.live()['phase'] == 'failed'
    assert run.live()['result'] is None


def test_optional_target_controls_reminder_only(start):
    run = start(cal_target_rise_c=1.0)
    switch_on(run)
    return_to_base(run)
    switch_off(run)
    run.action('arm_calibration')
    for i in range(30):
        run.send(4.8, 25.3125 + i * 0.02)
    assert run.live()['cal_rise_c'] > 0.375
    assert not run.live()['calibration_ready']
    for i in range(30, 53):
        run.send(4.8, 25.3125 + i * 0.02)
    assert run.live()['calibration_ready']
    assert run.live()['cal_k_spread_pct'] is not None


@pytest.mark.parametrize('bad', [
    {'baseline_c': None}, {'batch_masses_g': []}, {'batch_masses_g': [1]},
    {'batch_masses_g': [2.5, 0]}, {'batch_masses_g': [2.5, True]}, {'baseline_c': False},
    {'batch_masses_g': [2.5] * 101}, {'cal_target_rise_c': 0.1},
])
def test_invalid_plan_rejected_before_recording(start, bad):
    run = start()
    sample = dict(run.live()['sample'], **bad)
    run.client.post('/api/sessions/stop', json={}).raise_for_status()
    assert run.client.post('/api/sessions', json=dict(name='test', dissolution=sample)).status_code == 422


@pytest.mark.parametrize('base,plan', [(24.8, [2.5, 1.5, 2.5, 3.5, 4]), (0, [2.5])])
def test_full_demo_loop(tmp_path, base, plan):
    monitor = Monitor(mode='demo', db_path=tmp_path / 'demo.db')

    class Driver:
        steps = 0
        done = False

        def is_set(self):
            return self.done

        def set(self):
            self.done = True

        def wait(self, _):
            self.steps += 1
            run = monitor.dissolution
            if run is None:
                monitor.begin('demo', '', dict(solute='KCl', mass_g=2.5, molar_mass_g_mol=74.55,
                                               baseline_c=base, batch_masses_g=plan))
                return
            state = run.snapshot()
            assert self.steps < 1000, (state['phase'], state['error'], state['notice'])
            action = None
            if state['power_on_ready'] or state['phase'] == 'await_calibration':
                action = 'demo_switch'
            elif state['addition_ready']:
                action = 'confirm_addition'
            elif state['cutoff_ready'] or state['calibration_ready']:
                action = 'demo_switch'
            elif state['phase'] == 'peak_ready':
                assert not state['error']
                action = 'arm_calibration'
            elif state['phase'] in ('complete', 'failed'):
                self.done = True
            if action:
                monitor.dissolution_action(monitor.active_id, action, dict(expected_batch=state['pending_addition']))

    monitor.stop_event = Driver()
    try:
        monitor._demo()
        state = monitor.dissolution.snapshot()
        assert state['phase'] == 'complete', state['error']
        assert state['baseline_c'] == base
        assert state['result']['molar_kj_mol'] > 0
        assert [b['mass_g'] for b in state['result']['batches']] == plan
        assert all(b['valid'] for b in state['result']['batches'])
    finally:
        monitor.close()
