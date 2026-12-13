"""One run of electrical compensation, afterheat observation and calibration."""
from collections import deque
from math import fsum
from statistics import median


ON_A = 0.05
OFF_A = 0.02
STARTUP_S = 8.0
MIN_FIT_S = 30.0
MIN_FIT_POINTS = 8
MIN_FIT_R2 = 0.97


def heating_power(frame):
    """Identify measured on/off states. None represents an uncertain reading."""
    current = frame.get('current_a')
    if current is None:
        return None
    flags = set(frame.get('quality_flags', []))
    if abs(current) <= OFF_A and (frame['valid'] or
            (frame.get('device_valid') and flags == {'NEGATIVE_POWER'})):
        return 0.0
    power = frame.get('power_w')
    if current >= ON_A and frame['valid'] and power is not None and power > 0:
        return power
    return None


class HeatingPulse:
    def __init__(self):
        self.start = self.end = None
        self.energy = self.edge_bound = 0.0
        self.last = None
        self.skipped = False
        self.points = deque(maxlen=64)

    def push(self, elapsed, power, maximum_gap):
        if power is None:
            self.skipped = True
            return
        if self.last is not None:
            start, previous = self.last
            span = elapsed - start
            if (previous or power) and (not 0 < span <= maximum_gap
                    or (previous and power and self.skipped)):
                raise ValueError('加热区间或开关时刻缺少连续的有效功率数据。')
            if not previous and power:
                self.start = (start + elapsed) / 2
            elif previous and not power:
                self.end = (start + elapsed) / 2
            if bool(previous) != bool(power):
                self.edge_bound += (previous + power) * span / 2
            self.energy += (previous + power) * span / 2
        self.last = (elapsed, power)
        self.skipped = False
        if power:
            self.points.append((elapsed, self.energy, power))

    def energy_at(self, t):
        for (a, ea, pa), (b, _, pb) in zip(self.points, list(self.points)[1:]):
            if a <= t <= b:
                dt = t - a
                return ea + dt * (pa + (pb - pa) * dt / (2 * (b - a)))
        return None


def calibration_fit(points, resolution):
    if len(points) < 3:
        return None
    energies, temperatures = zip(*(p[1:] for p in points))
    count = len(points)
    e_mean, t_mean = fsum(energies) / count, fsum(temperatures) / count
    e_var = fsum((e - e_mean) ** 2 for e in energies)
    t_var = fsum((t - t_mean) ** 2 for t in temperatures)
    cov = fsum((e - e_mean) * (t - t_mean) for e, t in zip(energies, temperatures))
    slope = cov / e_var if e_var else 0
    r2 = min(1.0, cov * cov / (e_var * t_var)) if e_var and t_var else 0.0
    span = max(temperatures) - min(temperatures)
    duration = points[-1][0] - points[0][0]
    heat_capacity = 1 / slope if slope >= 1e-9 else None
    minimum_rise = max(0.5, 8 * resolution)
    return dict(k_j_per_k=heat_capacity, points=count, r2=r2, span_c=span,
                duration_s=duration, min_span_c=minimum_rise,
                ready=(heat_capacity is not None and count >= MIN_FIT_POINTS
                       and span >= minimum_rise and duration >= MIN_FIT_S and r2 >= MIN_FIT_R2))


class DissolutionRun:
    def __init__(self, sample, maximum_gap, ticks_period, temperature_step):
        self.sample = sample
        self.maximum_gap = maximum_gap
        self.ticks_period = ticks_period
        self.temperature_step = temperature_step
        self.phase = 'baseline'
        self.error = None
        self.baseline = self.peak = self.off_temp = self.off_time = None
        self.peak_time = None
        self.peak_method = None
        self.minimum = None
        self.last_power = None
        self.last_t = None
        self.sensor_id = None
        self.has_sensor = False
        self.recent_temps = deque(maxlen=8)
        self.after_temps = deque(maxlen=12)
        self.last_off_sample = None
        self.compensation = HeatingPulse()
        self.calibration = HeatingPulse()
        self.pending_temps = deque()
        self.fit_points = []
        self.fit = None
        self.calibration_gap = False
        self.result = None

    def fail(self, message):
        self.error = message
        self.phase = 'failed'

    def action(self, action, elapsed):
        if action == 'arm_heating' and self.phase == 'baseline':
            if not self.baseline_ready():
                raise ValueError('请保持加热关闭，等基准温度稳定后再继续。')
            self.baseline = median(value for _, value in self.recent_temps)
            self.minimum = self.baseline
            self.compensation.push(elapsed, 0.0, self.maximum_gap)
            self.phase = 'await_heating'
        elif action == 'confirm_peak' and self.phase == 'afterheat':
            if not self.plateau_ready():
                raise ValueError('请继续观察断电后的温度，等峰值出现或温度保持稳定。')
            self.accept_peak('manual_plateau')
        elif action == 'arm_calibration' and self.phase == 'peak_ready':
            if self.last_power != 0 or self.last_t is None or elapsed - self.last_t[0] > 3:
                raise ValueError('请先关闭加热，确认温度探头有新读数，再准备标定。')
            self.calibration = HeatingPulse()
            self.calibration.push(elapsed, 0.0, self.maximum_gap)
            self.pending_temps.clear()
            self.fit_points.clear()
            self.fit = None
            self.calibration_gap = False
            self.error = None
            self.phase = 'await_calibration'
        else:
            raise ValueError('当前实验阶段无法执行这项操作。')

    def baseline_ready(self):
        if self.last_power != 0 or len(self.recent_temps) < 5:
            return False
        values = [t for _, t in self.recent_temps]
        return max(values) - min(values) <= max(0.04, self.temperature_step * 1.05)

    def plateau_ready(self):
        if self.last_power != 0 or self.peak is None or len(self.after_temps) < 6:
            return False
        t, _ = self.after_temps[-1]
        return (len(self.after_temps) == self.after_temps.maxlen and t - self.peak_time >= 15
                and all(v == self.peak for _, v in self.after_temps))

    def accept_peak(self, method):
        self.peak_method = method
        self.phase = 'peak_ready'

    def sample_temperature(self, frame, elapsed):
        if not frame.get('temperature_new_sample') or not frame.get('temperature_valid'):
            return None
        # Use one scale throughout and keep short peaks free of display smoothing.
        temperature = frame.get('temperature_raw_c')
        tick = frame.get('temperature_sample_ticks_ms')
        power_tick = frame['sample_ticks_ms']
        if tick is None and frame.get('temperature_age_ms') is not None and frame.get('ticks_ms') is not None:
            tick = frame['ticks_ms'] - frame['temperature_age_ms']
        if temperature is None or tick is None:
            return None
        half = self.ticks_period // 2
        delta = ((tick - power_tick + half) % self.ticks_period - half) / 1000
        if not -3 <= delta <= 2:
            return None
        point = (elapsed + delta, temperature)
        if point[0] < 0 or (self.last_t and point[0] <= self.last_t[0]):
            return None
        self.last_t = point
        return point

    def observe_afterheat(self, point):
        if point is None or point[0] < self.off_time:
            return
        self.after_temps.append(point)
        t, value = point
        if self.peak is None or value > self.peak:
            self.peak, self.peak_time = value, t
        below = list(self.after_temps)[-3:]
        if (len(below) == 3 and t - self.off_time >= 8 and t - self.peak_time >= 3
                and all(v < self.peak and stamp > self.peak_time for stamp, v in below)):
            self.accept_peak('observed_decline')

    def settle_calibration(self, elapsed, point):
        if point is not None:
            self.pending_temps.append(point)
        while self.pending_temps and self.pending_temps[0][0] <= elapsed:
            t, value = self.pending_temps.popleft()
            if t < self.calibration.start + STARTUP_S:
                continue
            energy = self.calibration.energy_at(t)
            if energy is not None:
                self.fit_points.append((t, energy, value))
                self.fit = calibration_fit(self.fit_points, self.temperature_step)

    def finish_calibration(self):
        if self.calibration_gap or not self.fit or not self.fit['ready']:
            self.error = '本段加热数据未达到标定条件，可以用同一杯溶液重新标定。'
            self.phase = 'peak_ready'
            return
        delta = self.peak - self.baseline
        k = self.fit['k_j_per_k']
        energy = self.compensation.energy
        quality = []
        if self.off_temp is None or abs(self.off_temp - self.baseline) > max(0.03, self.temperature_step * 1.05):
            quality.append('cutoff_away_from_baseline')
        if self.baseline - self.minimum < max(0.05, 2 * self.temperature_step):
            quality.append('dissolution_drop_unresolved')
        if delta <= 0:
            quality.append('afterheat_unresolved')
        elif delta < 2 * self.temperature_step:
            quality.append('afterheat_near_resolution')
        heat = k * delta if delta > 0 else None
        corrected = energy - heat if heat is not None else None
        if corrected is not None and corrected <= 0:
            quality.append('nonpositive_corrected_heat')
        if any(flag in quality for flag in ('cutoff_away_from_baseline', 'nonpositive_corrected_heat',
                                            'dissolution_drop_unresolved')):
            corrected = None
        moles = self.sample['mass_g'] / self.sample['molar_mass_g_mol']
        self.result = dict(k_j_per_k=k, baseline_c=self.baseline, peak_c=self.peak,
                           cutoff_temperature_c=self.off_temp, peak_method=self.peak_method,
                           overshoot_c=delta, compensation_j=energy, afterheat_j=heat,
                           energy_per_temperature_step_j=k * self.temperature_step,
                           switch_energy_bound_j=self.compensation.edge_bound,
                           dissolution_j=corrected, sample_mol=moles,
                           molar_kj_mol=None if corrected is None else corrected / moles / 1000,
                           quality_flags=quality)
        self.phase = 'complete'

    def update(self, frame):
        if self.phase in ('complete', 'failed'):
            return
        elapsed = frame['elapsed_s']
        power = heating_power(frame)
        sensor = frame.get('temperature_sensor_id')
        if self.phase == 'baseline':
            if power != 0 or not frame['temperature_valid'] or (
                    self.has_sensor and sensor != self.sensor_id) or not frame['interval_continuous']:
                self.recent_temps.clear()
                self.last_t = None
            self.has_sensor, self.sensor_id = True, sensor
        elif ('STREAM_BREAK' in frame['host_flags'] or sensor != self.sensor_id):
            self.fail('设备数据流中断或温度探头发生变化，请结束记录并重新实验。')
            return
        elif self.phase == 'afterheat' and not frame['interval_continuous']:
            self.fail('断电后采样中断，可能错过余温峰值。')
            return
        previous_temperature = self.last_t
        point = self.sample_temperature(frame, elapsed)
        self.last_power = power
        if self.phase == 'baseline':
            if power == 0 and point is not None:
                self.recent_temps.append(point)
        elif self.phase in ('await_heating', 'heating'):
            if point is not None:
                self.minimum = min(self.minimum, point[1])
            try:
                if not frame['interval_continuous']:
                    self.compensation.skipped = True
                self.compensation.push(elapsed, power, self.maximum_gap)
            except ValueError as exc:
                self.fail(str(exc))
                return
            if self.compensation.start is not None:
                self.phase = 'heating'
            if self.compensation.end is not None:
                self.phase = 'afterheat'
                self.off_time = self.compensation.end
                self.last_off_sample = elapsed
                sample = point if point is not None and point[0] <= self.off_time else previous_temperature
                if sample and 0 <= self.off_time - sample[0] <= 3:
                    self.off_temp = sample[1]
                self.observe_afterheat(point)
        elif self.phase == 'afterheat':
            if power:
                self.fail('观察余温期间检测到重新通电，无法确定这一轮的自然峰值。')
                return
            if self.last_t is None or elapsed - self.last_t[0] > 3:
                self.fail('断电后温度数据缺失，无法确定余温峰值。')
                return
            if power == 0:
                self.last_off_sample = elapsed
            elif elapsed - self.last_off_sample > self.maximum_gap:
                self.fail('无法连续确认加热已关闭，请核对电流采样。')
                return
            self.observe_afterheat(point)
        elif self.phase in ('await_calibration', 'calibrating'):
            try:
                if not frame['interval_continuous']:
                    self.calibration.skipped = True
                self.calibration.push(elapsed, power, self.maximum_gap)
            except ValueError:
                self.calibration_gap = True
            if self.calibration.start is not None:
                self.phase = 'calibrating'
            if self.phase == 'calibrating':
                if self.last_t is None or elapsed - self.last_t[0] > 3:
                    self.calibration_gap = True
                if power and not self.calibration_gap:
                    self.settle_calibration(elapsed, point)
                elif power == 0:
                    self.finish_calibration()
            elif self.calibration_gap and power == 0:
                self.finish_calibration()

    def snapshot(self):
        return dict(phase=self.phase, sample=self.sample, error=self.error, fit=self.fit,
                    baseline_c=self.baseline, cutoff_temperature_c=self.off_temp,
                    minimum_c=self.minimum, measured_power_w=self.last_power,
                    overshoot_c=None if self.peak is None else self.peak - self.baseline,
                    peak_c=self.peak, cutoff_time_s=self.off_time, peak_time_s=self.peak_time,
                    peak_method=self.peak_method, compensation_start_s=self.compensation.start,
                    calibration_start_s=self.calibration.start, calibration_stop_s=self.calibration.end,
                    compensation_j=self.compensation.energy, temperature_step_c=self.temperature_step,
                    baseline_ready=self.baseline_ready(), plateau_ready=self.plateau_ready(),
                    result=self.result)
