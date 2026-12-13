"""Check energy accounting and serial input boundaries without ADC hardware."""

import json

import pytest

from heater_monitor.core import Integrator, parse_line


def frame(**overrides):
    result = {
        "seq": 0,
        "sample_ticks_ms": 1000,
        "ticks_ms": 1100,
        "window_ms": 200,
        "pairs": 4,
        "source_voltage_v": 5.0,
        "shunt_voltage_v": 0.06,
        "heater_voltage_v": 4.94,
        "current_a": 0.6,
        "power_w": 3.0,
        "energy_j": 0.0,
        "energy_wh": 0.0,
        "integrated_time_s": 0.0,
        "missing_time_s": 0.0,
        "valid": True,
        "quality_flags": [],
    }
    result.update(overrides)
    return result


def test_three_watts_irregular_intervals_use_elapsed_time():
    acc = Integrator()
    first = acc.push(frame(), 10.0)
    assert first["session_energy_j"] == 0
    acc.push(frame(seq=1), 10.3)
    result = acc.push(frame(seq=2), 11.7)
    assert result["session_energy_j"] == pytest.approx(5.1)
    assert result["session_integrated_time_s"] == pytest.approx(1.7)
    assert result["session_missing_time_s"] == 0


def test_varying_power_uses_trapezoid_not_last_sample_only():
    acc = Integrator()
    acc.push(frame(power_w=2.0), 0.0)
    result = acc.push(frame(seq=1, power_w=4.0), 1.0)
    assert result["session_energy_j"] == pytest.approx(3.0)


def test_invalid_frame_breaks_both_adjacent_intervals():
    acc = Integrator()
    acc.push(frame(), 0.0)
    acc.push(frame(seq=1, valid=False, power_w=None,
                   quality_flags=["ADC_INPUT_NEAR_LIMIT"]), 0.5)
    result = acc.push(frame(seq=2), 1.0)
    assert result["session_energy_j"] == 0
    assert result["session_missing_time_s"] == pytest.approx(1.0)
    result = acc.push(frame(seq=3), 1.5)
    assert result["session_energy_j"] == pytest.approx(1.5)
    assert result["session_integrated_time_s"] == pytest.approx(0.5)


def test_long_gap_is_missing_not_large_assumed_energy():
    acc = Integrator(max_gap_s=2.0)
    acc.push(frame(), 0.0)
    result = acc.push(frame(seq=1), 10.0)
    assert result["session_energy_j"] == 0
    assert result["session_missing_time_s"] == pytest.approx(10.0)
    result = acc.push(frame(seq=2), 10.5)
    assert result["session_energy_j"] == pytest.approx(1.5)


def test_restart_or_dropped_sequence_is_explicit_discontinuity():
    acc = Integrator()
    acc.push(frame(seq=40), 0.0)
    acc.push(frame(seq=41), 0.5)
    result = acc.push(frame(seq=0), 1.0, continuous=False)
    assert result["session_energy_j"] == pytest.approx(1.5)
    assert result["session_missing_time_s"] == pytest.approx(0.5)
    result = acc.push(frame(seq=1), 1.5)
    assert result["session_energy_j"] == pytest.approx(3.0)


@pytest.mark.parametrize("invalid_power", [None, -1.0])
def test_unusable_power_cannot_reduce_or_increase_energy(invalid_power):
    acc = Integrator()
    acc.push(frame(), 0.0)
    acc.push(frame(seq=1), 0.5)
    result = acc.push(frame(seq=2, power_w=invalid_power), 1.0)
    assert result["session_energy_j"] == pytest.approx(1.5)
    assert result["session_missing_time_s"] == pytest.approx(0.5)


def test_zero_power_remains_valid_and_counts_time():
    acc = Integrator()
    acc.push(frame(power_w=0.0), 0.0)
    result = acc.push(frame(seq=1, power_w=0.0), 0.5)
    assert result["session_energy_j"] == 0
    assert result["session_integrated_time_s"] == pytest.approx(0.5)
    assert result["session_missing_time_s"] == 0


def test_flagged_sample_does_not_integrate_even_if_device_says_valid():
    acc = Integrator()
    acc.push(frame(), 0.0)
    result = acc.push(frame(seq=1, quality_flags=["SATURATED"]), 0.5)
    assert result["session_energy_j"] == 0
    assert result["session_missing_time_s"] == pytest.approx(0.5)


def test_device_energy_is_not_used_as_session_start_value():
    acc = Integrator()
    result = acc.push(frame(energy_j=5000.0), 100.0)
    assert result["session_energy_j"] == 0
    result = acc.push(frame(seq=1, energy_j=5001.5), 100.5)
    assert result["session_energy_j"] == pytest.approx(1.5)


@pytest.mark.parametrize("line", ["", "# INFO ready", ">>> ", "MPY: soft reboot", "乱码日志"])
def test_console_noise_does_not_become_sample(line):
    assert parse_line(line) is None


def test_ready_event_is_preserved_as_event_not_sample():
    event = {"event": "ready", "shunt_ohms": 0.1, "buffer_on": False}
    assert parse_line(json.dumps(event)) == event


def test_valid_frame_preserves_device_energy_and_nulls():
    parsed = parse_line(json.dumps(frame(energy_j=55.1, valid=False,
                                        power_w=None, quality_flags=None)))
    assert parsed["energy_j"] == 55.1
    assert parsed["power_w"] is None
    assert parsed["valid"] is False
    assert parsed["quality_flags"] == []


def test_fallback_to_legacy_ticks_preserves_usable_timestamp():
    sample = frame()
    del sample["sample_ticks_ms"]
    parsed = parse_line(json.dumps(sample))
    assert parsed["sample_ticks_ms"] == sample["ticks_ms"]


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_numeric_values_are_rejected(bad_value):
    with pytest.raises(ValueError):
        parse_line(json.dumps(frame(source_voltage_v=bad_value)))


@pytest.mark.parametrize("bad_seq", [-1, 0.5, "2", True, None])
def test_invalid_sequence_is_rejected(bad_seq):
    with pytest.raises(ValueError):
        parse_line(json.dumps(frame(seq=bad_seq)))


@pytest.mark.parametrize("bad_timestamp", [-1, 1.5, "100", True])
def test_invalid_sample_timestamp_is_rejected(bad_timestamp):
    with pytest.raises(ValueError):
        parse_line(json.dumps(frame(sample_ticks_ms=bad_timestamp)))


@pytest.mark.parametrize("bad_valid", [0, 1, "true", None])
def test_valid_flag_must_be_boolean(bad_valid):
    with pytest.raises(ValueError):
        parse_line(json.dumps(frame(valid=bad_valid)))


@pytest.mark.parametrize("bad_flags", ["SATURATED", [1], {"fault": True}, "", 0, False, {}])
def test_quality_flags_cannot_be_ambiguous(bad_flags):
    with pytest.raises(ValueError):
        parse_line(json.dumps(frame(quality_flags=bad_flags)))


def test_truncated_json_is_rejected():
    with pytest.raises(ValueError):
        parse_line('{"seq": 1, "valid":')
