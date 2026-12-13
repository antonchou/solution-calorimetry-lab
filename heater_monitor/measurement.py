"""Traceable voltage correction and temperature estimation for the monitor."""
import math
from collections import deque


def fit_temperature(points):
    """Fit probe = offset + slope * reference, then invert for correction."""
    if not points:
        return None
    if not 2 <= len(points) <= 50:
        raise ValueError('温度校准需要 2 至 50 组探头均值与参考温度。')
    for point in points:
        for key in ('probe_c', 'reference_c'):
            value = point.get(key)
            if type(value) not in (int, float) or not math.isfinite(value) or not -10 <= value <= 100:
                raise ValueError('校准温度须为 -10 至 100 ℃ 范围内的有限数值。')
    x = [p['reference_c'] for p in points]
    y = [p['probe_c'] for p in points]
    xm, ym = math.fsum(x) / len(x), math.fsum(y) / len(y)
    variance = math.fsum((v - xm) ** 2 for v in x)
    if variance < 1e-12:
        raise ValueError('请在至少两个不同的参考温度下采集校准点。')
    slope = math.fsum((a - xm) * (b - ym) for a, b in zip(x, y)) / variance
    if not 0.5 <= slope <= 1.5:
        raise ValueError('校准斜率异常，请核对两列温度、单位和恒温条件。')
    offset = ym - slope * xm
    residuals = [(v - offset) / slope - ref for v, ref in zip(y, x)]
    return {'gain': 1 / slope, 'offset_c': -offset / slope,
            'probe_min_c': min(y), 'probe_max_c': max(y),
            'fit_rmse_c': math.sqrt(math.fsum(v * v for v in residuals) / len(y)),
            'point_count': len(points)}


def correct_electrical(frame, wire_resistance):
    """Preserve pairwise device power and subtract R * mean(I**2)."""
    frame['device_heater_voltage_v'] = frame['heater_voltage_v']
    frame['device_power_w'] = frame['power_w']
    frame['wire_resistance_ohms'] = wire_resistance
    frame['wire_voltage_v'] = None
    frame['wire_power_w'] = None
    frame['electrical_correction_status'] = 'wire_unmeasured'
    current = frame['current_a']
    if current is None or frame['heater_voltage_v'] is None:
        return
    frame['wire_voltage_v'] = current * wire_resistance
    frame['heater_voltage_v'] -= frame['wire_voltage_v']
    if wire_resistance == 0:
        return
    mean_squared = frame.get('current_squared_mean_a2')
    if mean_squared is None:
        frame['quality_flags'].append('WIRE_CORRECTION_NEEDS_FIRMWARE')
        frame['power_w'] = None
        frame['electrical_correction_status'] = 'needs_firmware'
        return
    if mean_squared < current * current - 1e-6:
        frame['quality_flags'].append('INVALID_CURRENT_SECOND_MOMENT')
        frame['power_w'] = None
        return
    frame['wire_power_w'] = mean_squared * wire_resistance
    frame['electrical_correction_status'] = 'wire_model_corrected'
    if frame['power_w'] is not None:
        frame['power_w'] -= frame['wire_power_w']
    if frame['heater_voltage_v'] < -0.001:
        frame['quality_flags'].append('WIRE_RESISTANCE_TOO_LARGE')


class TemperatureProcessor:
    """Causal five-conversion local linear fit with raw data retained."""
    def __init__(self, settings, ticks_period):
        self.settings = settings
        self.calibration = fit_temperature(settings.get('temperature_points', []))
        self.period = ticks_period
        self.reset()

    def reset(self):
        self.points = deque(maxlen=5)
        self.stable_points = deque(maxlen=20)
        self.last_tick = None
        self.sensor_id = None
        self.seconds = 0.0
        self.result = {}

    def process(self, frame, continuous):
        raw = frame.get('temperature_c')
        sensor_id = frame.get('temperature_sensor_id')
        if not continuous or sensor_id != self.sensor_id:
            self.reset()
        self.sensor_id = sensor_id
        frame.update(temperature_raw_c=raw, temperature_calibrated_c=None,
                     temperature_estimate_c=None, temperature_fit_points=0,
                     temperature_new_sample=False, temperature_calibration_status='uncalibrated',
                     temperature_fit_status='unavailable', temperature_window_mean_c=None,
                     temperature_window_range_c=None, temperature_window_count=0)
        age = frame.get('temperature_age_ms')
        if (frame.get('temperature_valid') is not True or raw is None
                or (age is not None and not 0 <= age <= 3000)):
            self.reset()
            frame['temperature_valid'] = False
            return
        corrected = raw
        calibration_status = 'uncalibrated'
        if self.calibration:
            c = self.calibration
            if sensor_id != self.settings.get('temperature_sensor_id'):
                calibration_status = 'sensor_mismatch'
            else:
                corrected = c['gain'] * raw + c['offset_c']
                calibration_status = ('calibrated' if c['probe_min_c'] <= raw <= c['probe_max_c']
                                      else 'extrapolated')
        frame['temperature_calibrated_c'] = corrected
        frame['temperature_calibration_status'] = calibration_status
        tick = frame.get('temperature_sample_ticks_ms')
        if tick is None and age is not None and type(frame.get('ticks_ms')) is int:
            tick = (frame['ticks_ms'] - int(age)) % self.period
        if tick is None:
            self.reset()
            frame['temperature_estimate_c'] = corrected
            frame['temperature_fit_status'] = 'timestamp_missing'
            return
        if tick == self.last_tick:
            frame.update(self.result)
            return
        delta = 0.0 if self.last_tick is None else (
            (tick - self.last_tick + self.period // 2) % self.period - self.period // 2) / 1000
        if self.last_tick is not None and (delta <= 0 or delta > 3):
            self.reset()
            self.sensor_id = sensor_id
            delta = 0.0
        self.seconds += delta
        self.last_tick = tick
        self.stable_points.append(raw)
        # Retain a real rapid change immediately instead of fitting across a jump.
        rapid_change = bool(self.points and abs(corrected - self.points[-1][1]) > 0.25)
        if rapid_change:
            self.points.clear()
        self.points.append((self.seconds, corrected))
        estimate = corrected
        fit_status = 'rapid_change' if rapid_change else 'warming_up'
        if len(self.points) >= 3:
            times = [t - self.seconds for t, _ in self.points]
            values = [v for _, v in self.points]
            xm, ym = math.fsum(times) / len(times), math.fsum(values) / len(values)
            xx = math.fsum((t - xm) ** 2 for t in times)
            slope = math.fsum((t - xm) * (v - ym) for t, v in zip(times, values)) / xx
            estimate = max(min(values), min(max(values), ym - slope * xm))
            fit_status = 'local_linear'
        self.result = {
            'temperature_estimate_c': estimate,
            'temperature_fit_points': len(self.points), 'temperature_fit_status': fit_status,
            'temperature_window_mean_c': math.fsum(self.stable_points) / len(self.stable_points),
            'temperature_window_range_c': max(self.stable_points) - min(self.stable_points),
            'temperature_window_count': len(self.stable_points)}
        frame.update(self.result)
        frame['temperature_new_sample'] = True
