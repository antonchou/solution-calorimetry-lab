"""One run of electrical compensation, multi-batch dissolution, afterheat observation and K calibration."""
from collections import deque
from math import fsum
from statistics import median


ON_A = 0.05
OFF_A = 0.02
STARTUP_S = 8.0
MIN_FIT_S = 20.0
MIN_FIT_POINTS = 6
MIN_FIT_R2 = 0.96
MIN_CAL_DURATION_S = 20.0
MIN_CAL_POWER_POINTS = 6
MIN_CAL_TEMP_POINTS = 6
MAX_TEMP_AGE_S = 3.0
# Allow for rounding when subtracting calibrated temperatures.
TEMP_EPS_C = 1e-9
# Frame times sum millisecond intervals; roundoff must not move a sample
# taken exactly at the switch back into the heating period.
TIME_EPS_S = 1e-9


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
        self.points = deque(maxlen=128)
        self.first_power_time = None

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
                self.first_power_time = elapsed
            elif previous and not power:
                self.end = (start + elapsed) / 2
            if bool(previous) != bool(power):
                self.edge_bound += (previous + power) * span / 2
            self.energy += (previous + power) * span / 2
        self.last = (elapsed, power)
        self.skipped = False
        if power:
            self.points.append((elapsed, self.energy, power))

    @property
    def duration_s(self):
        if self.start is None:
            return 0.0
        end = self.end if self.end is not None else (self.last[0] if self.last else self.start)
        return max(0.0, end - self.start)

    @property
    def mean_power_w(self):
        dur = self.duration_s
        return self.energy / dur if dur > 0 else 0.0

    def energy_at(self, t):
        if (self.points and self.first_power_time == self.points[0][0]
                and self.start <= t <= self.first_power_time):
            return (t - self.start) * self.points[0][2]
        if self.points and self.end is not None and self.points[-1][0] <= t <= self.end:
            return self.energy - self.points[-1][2] * (self.end - t)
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
    minimum_rise = max(0.35, 6 * resolution)
    return dict(k_j_per_k=heat_capacity, points=count, r2=r2, span_c=span,
                duration_s=duration, min_span_c=minimum_rise,
                ready=(heat_capacity is not None and count >= MIN_FIT_POINTS
                       and span + TEMP_EPS_C >= minimum_rise and duration >= MIN_FIT_S and r2 >= MIN_FIT_R2))


class DissolutionRun:
    """
    A single compensation pulse may cover several additions. Measure K in
    the same solution after observing the final compensation peak. Only
    post-switch-off temperatures determine the final calibration peak.
    """
    def __init__(self, sample, maximum_gap, ticks_period, temperature_step):
        self.sample = sample
        self.maximum_gap = maximum_gap
        self.ticks_period = ticks_period
        self.temperature_step = temperature_step
        self.solvent_volume_ml = sample.get('solvent_volume_ml')
        self.batches = [dict(
            batch_index=1,
            solute=sample['solute'],
            mass_g=sample['mass_g'],
            molar_mass_g_mol=sample['molar_mass_g_mol'],
            compensation_j=0.0,
            duration_s=0.0,
            minimum_c=None,
            edge_bound_j=0.0,
            temp_valid_frames=0,
            temp_total_frames=0,
            max_temp_gap_s=0.0,
            last_temp_seen_s=None,
            completed=False
        )]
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
        self.recent_points = deque(maxlen=4)
        self.pending_compensation = deque()
        self.batch_start_time = None
        self.after_temps = deque(maxlen=12)
        self.cal_after_temps = deque(maxlen=12)
        self.last_cal_heating = None
        self.cal_on_event = None
        self.cal_off_event = None
        self.last_off_sample = None
        self.compensation = HeatingPulse()
        self.calibration = HeatingPulse()
        self.cal_start_time = None
        self.cal_base_temp = None
        self.cal_base_time = None
        self.cal_base_age_s = None
        self.cal_base_locked = False
        self.cal_base_spike = False
        self.cal_power_samples = 0
        self.cal_temp_samples = 0
        self.cal_peak_temp = None
        self.cal_peak_time = None
        self.cal_off_time = None
        self._last_elapsed = None
        self.pending_temps = deque()
        self.fit_points = []
        self.fit = None
        self.calibration_gap = False
        self.isolated_peak_spike = False
        self.events = []
        self.result = None

    def _record_event(self, elapsed, kind, label, temp_c=None):
        self.events.append({
            'elapsed_s': round(elapsed, 3),
            'kind': kind,
            'label': label,
            'temp_c': temp_c
        })

    def _select_temp(self, frame):
        # Prefer calibrated temperature if user configured reference probe calibration, else raw
        status = frame.get('temperature_calibration_status')
        if status in ('calibrated', 'extrapolated') and frame.get('temperature_calibrated_c') is not None:
            return frame.get('temperature_calibrated_c')
        return frame.get('temperature_raw_c')

    def fail(self, message):
        self.error = message
        self.phase = 'failed'

    def action(self, action, elapsed, extra=None):
        extra = extra or {}
        if action == 'arm_heating' and self.phase == 'baseline':
            if not self.baseline_ready():
                raise ValueError('请保持加热关闭，等基准温度稳定后再继续。')
            self.baseline = median(value for _, value in self.recent_temps)
            self.minimum = self.baseline
            self.batches[0]['start_temp_c'] = self.baseline
            self.batches[0]['minimum_c'] = self.baseline
            self.compensation.push(elapsed, 0.0, self.maximum_gap)
            self.batch_start_time = elapsed
            self._record_event(elapsed, 'baseline', f'基准锁定 {self.baseline:.3f}℃', self.baseline)
            self.phase = 'await_heating'

        elif action == 'next_batch' and self.phase == 'heating':
            if extra.get('expected_batch') is not None and int(extra['expected_batch']) != len(self.batches):
                raise ValueError('当前批号已更新，请勿重复提交切批请求。')
            if not self.next_batch_ready(elapsed):
                raise ValueError('当前批次尚未完成降温回温、温度过期或功率未稳定，暂不能切换下一批。')
            mass_g = float(extra.get('mass_g', 0))
            if mass_g <= 0:
                raise ValueError('请输入下一份样品的加入质量（g）。')
            solute = str(extra.get('solute') or self.sample['solute']).strip()
            molar_mass = float(extra.get('molar_mass_g_mol') or self.sample['molar_mass_g_mol'])
            cur = self.batches[-1]
            # Account for the interval to the supplied action time, if any.
            extra_j = 0.0
            if self.compensation.last is not None and self.last_power and self.last_power > 0:
                dt_click = max(0.0, elapsed - self.compensation.last[0])
                extra_j = self.last_power * dt_click
            cur['compensation_j'] = self.compensation.energy + extra_j
            cur['duration_s'] = max(0.0, elapsed - (self.compensation.start or elapsed))
            cur['edge_bound_j'] = self.compensation.edge_bound
            cur['completed'] = True
            next_idx = len(self.batches) + 1
            self._record_event(elapsed, 'batch', f'第{next_idx}批加样 ({mass_g}g)', self.last_t[1] if self.last_t else None)
            # Reset pulse energy counter from `elapsed` onward so subsequent frames integrate seamlessly
            self.compensation = HeatingPulse()
            self.compensation.start = elapsed
            self.batch_start_time = elapsed
            self.compensation.last = (elapsed, self.last_power if (self.last_power and self.last_power > 0) else 0.0)
            cur_temp = self.last_t[1] if self.last_t else self.baseline
            self.batches.append(dict(
                batch_index=next_idx,
                solute=solute,
                mass_g=mass_g,
                molar_mass_g_mol=molar_mass,
                compensation_j=0.0,
                duration_s=0.0,
                start_temp_c=cur_temp,
                minimum_c=cur_temp,
                edge_bound_j=0.0,
                temp_valid_frames=0,
                temp_total_frames=0,
                max_temp_gap_s=0.0,
                last_temp_seen_s=elapsed,
                completed=False
            ))

        elif action == 'confirm_peak' and self.phase == 'afterheat':
            if not self.plateau_ready():
                raise ValueError('请继续观察断电后的温度，等峰值出现或温度保持稳定。')
            self.accept_peak('manual_plateau', elapsed)

        elif action == 'confirm_cal_peak' and self.phase == 'calibrating_afterheat':
            if not self.cal_plateau_ready():
                raise ValueError('标定余热仍在上升或未稳定，请稍候再确认峰值。')
            self.finish_calibration(elapsed)

        elif action == 'arm_calibration' and self.phase == 'peak_ready':
            if self.last_power != 0 or self.last_t is None or elapsed - self.last_t[0] > 3:
                raise ValueError('请先关闭加热，确认温度探头有新读数，再准备标定。')
            self.calibration = HeatingPulse()
            self.calibration.push(elapsed, 0.0, self.maximum_gap)
            self.cal_start_time = None
            self.cal_base_temp = None
            self.cal_base_time = None
            self.cal_base_age_s = None
            self.cal_base_locked = False
            self.cal_base_spike = False
            self.cal_power_samples = 0
            self.cal_temp_samples = 0
            self.cal_peak_temp = None
            self.cal_peak_time = None
            self.cal_off_time = None
            self.cal_after_temps.clear()
            self.last_cal_heating = None
            self.cal_on_event = None
            self.cal_off_event = None
            self.pending_temps.clear()
            self.fit_points.clear()
            self.fit = None
            self.calibration_gap = False
            self.error = None
            self._record_event(elapsed, 'cal_arm', f'准备标定 (当前 {self.last_t[1]:.3f}℃)', self.last_t[1])
            self.phase = 'await_calibration'
        else:
            raise ValueError('当前实验阶段无法执行这项操作。')

    def next_batch_ready(self, elapsed=None):
        if self.phase != 'heating' or self.last_power is None or self.last_power <= 0:
            return False
        ref_t = elapsed if elapsed is not None else self._last_elapsed
        if self.last_t is None or ref_t is None or (ref_t - self.last_t[0]) > MAX_TEMP_AGE_S:
            return False
        if self.compensation.start is None or ref_t <= self.compensation.start or self.compensation.energy <= 0:
            return False
        cur = self.batches[-1]
        start_temp = cur.get('start_temp_c', self.baseline)
        if not self._drop_resolved(start_temp, cur['minimum_c']):
            return False
        return abs(self.last_t[1] - self.baseline) <= max(0.05, 1.5 * self.temperature_step) + TEMP_EPS_C

    def _drop_resolved(self, start, minimum):
        return (start is not None and minimum is not None and
                start - minimum + TEMP_EPS_C >= max(0.05, 2 * self.temperature_step))

    def _update_cal_base(self):
        # Conversions arrive in time order. Two points on each side suffice
        # to check either nearest candidate against both its neighbours.
        points = self.recent_points
        start = self.cal_start_time
        self.cal_base_locked = len(points) >= 2 and points[-2][0] >= start
        if not points:
            return
        idx = min(range(len(points)), key=lambda i: (abs(points[i][0] - start), points[i][0] < start))
        ts, temp = points[idx]
        age = abs(ts - start)
        if age > MAX_TEMP_AGE_S:
            return
        if 0 < idx < len(points) - 1:
            left, right = points[idx - 1][1], points[idx + 1][1]
            tol = max(0.10, 2 * self.temperature_step) + TEMP_EPS_C
            if temp < min(left, right) - tol or temp > max(left, right) + tol:
                self.cal_base_spike = True
                self.cal_base_locked = True
                self.cal_base_temp = self.cal_base_time = self.cal_base_age_s = None
                self.cal_on_event['temp_c'] = None
                self.error = '标定起温出现孤立异常点，本段标定无效，请断电并待温度稳定后重新标定。'
                self._record_event(ts, 'cal_rejected', self.error, temp)
                return
        self.cal_base_temp, self.cal_base_time, self.cal_base_age_s = temp, ts, age
        self.cal_on_event['temp_c'] = temp

    def baseline_ready(self):
        if self.last_power != 0 or len(self.recent_temps) < 5:
            return False
        values = [t for _, t in self.recent_temps]
        return max(values) - min(values) <= max(0.04, self.temperature_step * 1.05) + TEMP_EPS_C

    def plateau_ready(self):
        if self.last_power != 0 or self.peak is None or len(self.after_temps) < 5:
            return False
        t, _ = self.after_temps[-1]
        return (t - self.peak_time >= 10
                and all(v <= self.peak for _, v in list(self.after_temps)[-5:]))

    def cal_plateau_ready(self):
        if self.last_power != 0 or self.cal_peak_temp is None or len(self.cal_after_temps) < 5:
            return False
        t, _ = self.cal_after_temps[-1]
        return (t - self.cal_peak_time >= 10
                and all(v <= self.cal_peak_temp for _, v in list(self.cal_after_temps)[-5:]))

    def accept_peak(self, method, elapsed=None):
        self.peak_method = method
        if elapsed is not None:
            self._record_event(self.peak_time or elapsed, 'peak', f'余温峰值 {self.peak:.3f}℃', self.peak)
        self.phase = 'peak_ready'

    def sample_temperature(self, frame, elapsed):
        if not frame.get('temperature_new_sample') or not frame.get('temperature_valid'):
            return None
        temperature = self._select_temp(frame)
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
        self.recent_points.append(point)
        return point

    def _peak_is_spike(self, points, peak, before_off):
        # A new sample supplies the right neighbour of the previous point.
        # For the first point after power-off, use the last pre-off reading.
        if len(points) < 2 or points[-2][1] != peak:
            return False
        left = points[-3][1] if len(points) >= 3 else before_off
        tol = max(0.10, 2.0 * self.temperature_step) + TEMP_EPS_C
        return left is not None and peak - left > tol and peak - points[-1][1] > tol

    def observe_afterheat(self, point):
        if point is None or point[0] < self.off_time:
            return
        self.after_temps.append(point)
        t, value = point
        if self.peak is None or value > self.peak:
            self.peak, self.peak_time = value, t
        if self.isolated_peak_spike or self._peak_is_spike(self.after_temps, self.peak, self.off_temp):
            self.isolated_peak_spike = True
            self.error = '检测到孤立温度尖峰，已保留原始读数并暂停自动结算，请人工复核。'
            return
        below = list(self.after_temps)[-3:]
        if (len(below) == 3 and t - self.off_time >= 8 and t - self.peak_time >= 3
                and all(v < self.peak and stamp > self.peak_time for stamp, v in below)):
            self.accept_peak('observed_decline', t)

    @property
    def cal_before_off(self):
        if self.cal_off_time is None or self.last_cal_heating is None:
            return None
        t, value = self.last_cal_heating
        return value if self.cal_off_time - t <= MAX_TEMP_AGE_S + TIME_EPS_S else None

    def observe_cal_afterheat(self, point):
        self.cal_after_temps.append(point)
        t, value = point
        if self.cal_peak_temp is None or value > self.cal_peak_temp:
            self.cal_peak_temp, self.cal_peak_time = value, t
        if self._peak_is_spike(self.cal_after_temps, self.cal_peak_temp, self.cal_before_off):
            self.phase = 'peak_ready'
            self.error = '标定余热出现孤立温度尖峰，本段标定无效，请确认温度稳定后重新标定。'
            self._record_event(t, 'cal_rejected', self.error, self.cal_peak_temp)
            return
        below = list(self.cal_after_temps)[-3:]
        if (len(below) == 3 and (self.cal_off_time is None or t - self.cal_off_time >= 8)
                and t - self.cal_peak_time >= 3
                and all(v < self.cal_peak_temp and stamp > self.cal_peak_time for stamp, v in below)):
            self.finish_calibration(t)

    def _route_calibration_temperatures(self, point):
        """Classify each independent conversion once using the power timeline."""
        if point is not None:
            self.pending_temps.append(point)
        confirmed = self.calibration.last[0]
        while self.pending_temps:
            t, value = self.pending_temps[0]
            if self.cal_off_time is None and t > confirmed + TIME_EPS_S:
                # An uncertain power frame cannot confirm that heating continued.
                break
            sample = self.pending_temps.popleft()
            if self.cal_off_time is not None and t >= self.cal_off_time - TIME_EPS_S:
                self.observe_cal_afterheat(sample)
                if self.phase != 'calibrating_afterheat':
                    self.pending_temps.clear()
                    break
                continue
            if t < self.calibration.start - TIME_EPS_S:
                continue
            self.cal_temp_samples += 1
            self.last_cal_heating = sample
            if self.cal_off_event is not None:
                self.cal_off_event['temp_c'] = self.cal_before_off
            if t < self.calibration.start + STARTUP_S:
                continue
            energy = self.calibration.energy_at(t)
            if energy is not None:
                self.fit_points.append((t, energy, value))
                self.fit = calibration_fit(self.fit_points, self.temperature_step)

    def finish_calibration(self, elapsed=None):
        base_temp = self.cal_base_temp
        if base_temp is None:
            self.error = '标定通电边界附近缺少新鲜温度采样，请确认探头正常上报后重新标定。'
            self.phase = 'peak_ready'
            return
        total_cal_j = self.calibration.energy
        total_cal_dt = (self.cal_peak_temp - base_temp) if self.cal_peak_temp is not None else 0.0
        min_rise = max(0.35, 6 * self.temperature_step)
        if (self.calibration_gap or total_cal_j <= 0
                or self.calibration.duration_s < MIN_CAL_DURATION_S
                or self.cal_power_samples < MIN_CAL_POWER_POINTS
                or self.cal_temp_samples < MIN_CAL_TEMP_POINTS
                or len(self.cal_after_temps) < 3
                or total_cal_dt + TEMP_EPS_C < min_rise):
            self.error = '本段标定加热时长、有效采样点数或平衡温升不足，可以用同一杯溶液重新标定。'
            self.phase = 'peak_ready'
            return
        k_total = total_cal_j / total_cal_dt
        if elapsed is not None:
            self._record_event(self.cal_peak_time or elapsed, 'cal_peak', f'标定余热结束 {self.cal_peak_temp:.3f}℃', self.cal_peak_temp)
        self.finish_with_k(k_total, method='equilibrium_total_heat', cal_total_j=total_cal_j, cal_total_dt=total_cal_dt)

    def _common_correction(self, heat, quality):
        return heat

    def finish_with_k(self, k, method='equilibrium_total_heat', cal_total_j=None, cal_total_dt=None):
        delta = self.peak - self.baseline
        quality = []
        if self.off_temp is None or abs(self.off_temp - self.baseline) > max(0.05, 1.5 * self.temperature_step) + TEMP_EPS_C:
            quality.append('cutoff_away_from_baseline')
        if not self._drop_resolved(self.baseline, self.minimum):
            quality.append('dissolution_drop_unresolved')
        if delta <= 0:
            quality.append('afterheat_unresolved')
        elif delta + TEMP_EPS_C < 2 * self.temperature_step:
            quality.append('afterheat_near_resolution')
        if self.isolated_peak_spike:
            quality.append('isolated_peak_spike')
        heat = k * delta if delta > 0 and not self.isolated_peak_spike else None
        heat = self._common_correction(heat, quality)
        # Equivalent heating time tw = Q_w / P_mean (paper Eq. 2.1.2)
        mean_p = self.calibration.mean_power_w or self.compensation.mean_power_w
        tw_s = (heat / mean_p) if (heat is not None and mean_p and mean_p > 0) else None

        # First-law energy balance for continuous heating across batches:
        # Batch 1 heats the wire from cold to steady hot (+Q_w stored); subsequent continuous batches
        # start and end at steady hot (net wire-heat change = 0), and Q_w is released once on final power-off.
        batch_results = []
        cum_mass = 0.0
        cum_moles = 0.0
        cum_raw_j = 0.0
        cum_corr_j = 0.0
        all_valid_so_far = not any(f in quality for f in ('cutoff_away_from_baseline', 'afterheat_unresolved'))
        for idx, b in enumerate(self.batches):
            b_comp = b['compensation_j']
            b_moles = b['mass_g'] / b['molar_mass_g_mol']
            b_afterheat = heat if idx == 0 else (0.0 if heat is not None else None)
            b_corr = (b_comp - b_afterheat) if b_afterheat is not None else None
            b_start = b.get('start_temp_c', self.baseline)
            b_flags = [f for f in quality if f in ('cutoff_away_from_baseline', 'afterheat_unresolved',
                        'isolated_peak_spike', 'initial_temperature_mismatch', 'cutoff_delay_excessive',
                        'return_not_recorded', 'addition_overshoot')]
            total_f = b.get('temp_total_frames', 0)
            valid_f = b.get('temp_valid_frames', 0)
            max_gap = b.get('max_temp_gap_s', 0.0)
            if not total_f or valid_f / total_f < 0.5 or max_gap > 6.0:
                b_flags.append('temperature_gap_during_compensation')
            if not self._drop_resolved(b_start, b['minimum_c']):
                b_flags.append('dissolution_drop_unresolved')
            if b_corr is not None and b_corr <= 0:
                b_flags.append('nonpositive_corrected_heat')
            for f in b_flags:
                if f not in quality:
                    quality.append(f)
            b_valid = len(b_flags) == 0
            all_valid_so_far = all_valid_so_far and b_valid
            cum_mass += b['mass_g']
            cum_moles += b_moles
            cum_raw_j += b_comp
            if all_valid_so_far and b_corr is not None:
                cum_corr_j += b_corr
            batch_results.append({
                'batch_index': b['batch_index'],
                'solute': b['solute'],
                'mass_g': b['mass_g'],
                'cum_mass_g': cum_mass,
                'molar_mass_g_mol': b['molar_mass_g_mol'],
                'moles': b_moles,
                'cum_moles': cum_moles,
                'cum_compensation_j': cum_raw_j,
                'cum_dissolution_j': cum_corr_j if all_valid_so_far else None,
                'compensation_j': b_comp,
                'afterheat_j': b_afterheat,
                'dissolution_j': b_corr if b_valid else None,
                'molar_kj_mol': (b_corr / b_moles / 1000.0) if (b_valid and b_corr is not None and b_moles > 0) else None,
                'cum_molar_kj_mol': (cum_corr_j / cum_moles / 1000.0) if (all_valid_so_far and cum_moles > 0) else None,
                'raw_molar_kj_mol': b_comp / b_moles / 1000.0 if b_moles > 0 else None,
                'valid': b_valid,
                'quality_flags': b_flags,
            })

        last_b = batch_results[-1]
        corrected = cum_corr_j if (all_valid_so_far and len(batch_results) > 1) else last_b['dissolution_j']
        if any(flag in quality for flag in ('cutoff_away_from_baseline', 'nonpositive_corrected_heat',
                                            'dissolution_drop_unresolved', 'afterheat_unresolved',
                                            'temperature_gap_during_compensation', 'isolated_peak_spike')) or not all_valid_so_far:
            corrected = None

        self.result = dict(
            k_j_per_k=k,
            k_method=method,
            solvent_volume_ml=self.solvent_volume_ml,
            cal_total_j=cal_total_j,
            cal_total_dt_c=cal_total_dt,
            cal_base_temp_c=self.cal_base_temp,
            cal_base_time_s=self.cal_base_time,
            cal_base_age_s=self.cal_base_age_s,
            cal_duration_s=self.calibration.duration_s if cal_total_j else None,
            cal_mean_power_w=self.calibration.mean_power_w if cal_total_j else None,
            dynamic_slope_k=self.fit['k_j_per_k'] if self.fit else None,
            baseline_c=self.baseline,
            peak_c=self.peak,
            cutoff_temperature_c=self.off_temp,
            peak_method=self.peak_method,
            overshoot_c=delta,
            equivalent_time_tw_s=tw_s,
            compensation_j=cum_raw_j if len(batch_results) > 1 else last_b['compensation_j'],
            afterheat_j=heat,
            energy_per_temperature_step_j=k * self.temperature_step,
            switch_energy_bound_j=fsum(b['edge_bound_j'] for b in self.batches),
            dissolution_j=corrected,
            sample_mol=cum_moles if len(batch_results) > 1 else last_b['moles'],
            molar_kj_mol=None if corrected is None else (last_b['cum_molar_kj_mol'] if len(batch_results) > 1 else last_b['molar_kj_mol']),
            batches=batch_results,
            quality_flags=quality
        )
        self.phase = 'complete'

    def _observe_minimum(self, point):
        if point[0] < self.batch_start_time:
            return
        self.minimum = min(self.minimum, point[1])
        batch = self.batches[-1]
        batch['minimum_c'] = min(batch['minimum_c'], point[1])

    def _update_compensation_totals(self):
        batch = self.batches[-1]
        batch['compensation_j'] = self.compensation.energy
        batch['duration_s'] = self.compensation.duration_s
        batch['edge_bound_j'] = self.compensation.edge_bound
        if self.compensation.end is not None:
            batch['completed'] = True

    def update(self, frame):
        if self.phase in ('complete', 'failed'):
            return
        elapsed = frame['elapsed_s']
        self._last_elapsed = elapsed
        power = heating_power(frame)
        sensor = frame.get('temperature_sensor_id')
        if self.phase == 'baseline':
            if power != 0 or not frame['temperature_valid'] or (
                    self.has_sensor and sensor != self.sensor_id) or not frame['interval_continuous']:
                self.recent_temps.clear()
                self.recent_points.clear()
                self.last_t = None
            self.has_sensor, self.sensor_id = True, sensor
        elif ('STREAM_BREAK' in frame['host_flags'] or sensor != self.sensor_id):
            self.fail('设备数据流中断或温度探头发生变化，请结束记录并重新实验。')
            return
        elif self.phase in ('afterheat', 'calibrating_afterheat') and not frame['interval_continuous']:
            self.fail('断电后采样中断，可能错过余温峰值。')
            return
        point = self.sample_temperature(frame, elapsed)
        self.last_power = power
        if self.phase == 'baseline':
            if power == 0 and point is not None:
                self.recent_temps.append(point)
        elif self.phase in ('await_heating', 'heating'):
            cur_b = self.batches[-1]
            if power or (power is None and self.phase == 'heating'):
                cur_b['temp_total_frames'] += 1
                temp_ok = bool(frame.get('temperature_valid')) and (
                    self.last_t is not None and (elapsed - self.last_t[0]) <= MAX_TEMP_AGE_S
                )
                if temp_ok:
                    cur_b['temp_valid_frames'] += 1
                    cur_b['last_temp_seen_s'] = elapsed
                else:
                    ref_s = cur_b['last_temp_seen_s']
                    if ref_s is None:
                        ref_s = self.compensation.start if self.compensation.start is not None else elapsed
                    cur_b['max_temp_gap_s'] = max(cur_b['max_temp_gap_s'], elapsed - ref_s)
            was_started = self.compensation.start is not None
            try:
                if not frame['interval_continuous']:
                    self.compensation.skipped = True
                self.compensation.push(elapsed, power, self.maximum_gap)
            except ValueError as exc:
                self.fail(str(exc))
                return
            # Temperature conversions can lead or lag a power frame. Only
            # attribute a minimum once the matching power interval is known.
            if point is not None:
                self.pending_compensation.append(point)
            end = self.compensation.end
            confirmed = self.compensation.last[0] if self.phase == 'heating' else elapsed
            if elapsed - confirmed > self.maximum_gap:
                self.fail('补偿加热期间缺少连续的有效功率数据。')
                return
            while self.pending_compensation and self.pending_compensation[0][0] <= confirmed:
                if end is not None and self.pending_compensation[0][0] >= end:
                    break
                self._observe_minimum(self.pending_compensation.popleft())
                if self.phase == 'failed':
                    return
            self._update_compensation_totals()
            if not was_started and self.compensation.start is not None:
                self.phase = 'heating'
                self._record_event(self.compensation.start, 'heat_on', '补偿加热开启', point[1] if point else None)
            if self.compensation.end is not None:
                self.phase = 'afterheat'
                self.off_time = self.compensation.end
                self.last_off_sample = elapsed
                sample = next((p for p in reversed(self.recent_points) if p[0] < self.off_time), None)
                if sample and self.off_time - sample[0] <= MAX_TEMP_AGE_S:
                    self.off_temp = sample[1]
                self._record_event(self.off_time, 'heat_off', '断电测余温', self.off_temp)
                while self.pending_compensation:
                    self.observe_afterheat(self.pending_compensation.popleft())
        elif self.phase == 'afterheat':
            if power:
                self.fail('观察余温期间检测到重新通电，无法确定这一轮的自然峰值。')
                return
            if self.last_t is None or elapsed - self.last_t[0] > 3:
                self.fail('断电后温度数据缺失，无法确定余温峰值。')
                return
            if point is not None and point[0] < self.off_time:
                self._observe_minimum(point)
                self.off_temp = point[1]
                next(e for e in reversed(self.events) if e['kind'] == 'heat_off')['temp_c'] = self.off_temp
            if power == 0:
                self.last_off_sample = elapsed
            elif elapsed - self.last_off_sample > self.maximum_gap:
                self.fail('无法连续确认加热已关闭，请核对电流采样。')
                return
            self.observe_afterheat(point)
        elif self.phase in ('await_calibration', 'calibrating'):
            was_cal_started = self.calibration.start is not None
            try:
                if not frame['interval_continuous']:
                    self.calibration.skipped = True
                self.calibration.push(elapsed, power, self.maximum_gap)
            except ValueError:
                self.calibration_gap = True
            if not was_cal_started and self.calibration.start is not None:
                self.phase = 'calibrating'
                self.cal_start_time = self.calibration.start
                self._record_event(self.cal_start_time, 'cal_on', '标定加热开启')
                self.cal_on_event = self.events[-1]
            if self.phase == 'calibrating':
                if self.last_t is None or elapsed - self.last_t[0] > MAX_TEMP_AGE_S:
                    self.calibration_gap = True
                if not self.cal_base_locked:
                    self._update_cal_base()
                if self.cal_base_spike:
                    if power == 0:
                        self.error = '标定起温出现孤立异常点，本段标定无效，请待温度稳定后重新标定。'
                        self._record_event(self.calibration.end or elapsed, 'cal_off', '无效标定已断电')
                        self.phase = 'peak_ready'
                    return
                if elapsed - self.calibration.last[0] > self.maximum_gap:
                    self.calibration_gap = True
                if self.calibration_gap:
                    self.pending_temps.clear()
                    if power == 0:
                        self.finish_calibration(elapsed)
                    return
                if power:
                    self.cal_power_samples += 1
                elif power == 0:
                    self.cal_off_time = self.calibration.end
                    self.last_off_sample = elapsed
                    self._record_event(self.cal_off_time, 'cal_off', '标定断电，等待余热释放完', self.cal_before_off)
                    self.cal_off_event = self.events[-1]
                    self.phase = 'calibrating_afterheat'
                self._route_calibration_temperatures(point)
            elif self.calibration_gap and power == 0:
                self.finish_calibration(elapsed)
        elif self.phase == 'calibrating_afterheat':
            if power:
                self.fail('标定余热观察期间检测到重新通电。')
                return
            if self.last_t is None or elapsed - self.last_t[0] > MAX_TEMP_AGE_S:
                self.fail('标定断电后温度数据缺失。')
                return
            if power == 0:
                self.last_off_sample = elapsed
            elif self.last_off_sample is not None and elapsed - self.last_off_sample > self.maximum_gap:
                self.fail('标定断电后无法连续确认加热已关闭，请核对电流采样。')
                return
            self._route_calibration_temperatures(point)

    def live_k(self):
        if self.result and self.result.get('k_j_per_k'):
            return self.result['k_j_per_k']
        if (self.phase not in ('calibrating', 'calibrating_afterheat') or self.calibration_gap
                or self.cal_base_spike or not self.cal_base_locked):
            return None
        estimate_temp = self.cal_peak_temp
        if self.phase == 'calibrating' and self.last_cal_heating:
            estimate_temp = self.last_cal_heating[1]
        if self.cal_base_temp is not None and estimate_temp is not None and self.calibration.energy > 0:
            dt = estimate_temp - self.cal_base_temp
            if dt > 0:
                return self.calibration.energy / dt
        if self.fit and self.fit.get('k_j_per_k'):
            return self.fit['k_j_per_k']
        return None

    def snapshot(self):
        cur_batch = self.batches[-1]
        return dict(
            phase=self.phase,
            sample=self.sample,
            solvent_volume_ml=self.solvent_volume_ml,
            cal_live_k_j_per_k=self.live_k(),
            batches=self.batches,
            current_batch=cur_batch,
            events=self.events,
            error=self.error,
            fit=self.fit,
            baseline_c=self.baseline,
            cutoff_temperature_c=self.off_temp,
            minimum_c=self.minimum,
            measured_power_w=self.last_power,
            overshoot_c=None if self.peak is None else self.peak - self.baseline,
            peak_c=self.peak,
            cutoff_time_s=self.off_time,
            peak_time_s=self.peak_time,
            peak_method=self.peak_method,
            compensation_start_s=self.compensation.start,
            compensation_duration_s=self.compensation.duration_s,
            compensation_mean_power_w=self.compensation.mean_power_w,
            calibration_start_s=self.calibration.start,
            calibration_stop_s=self.calibration.end,
            calibration_duration_s=self.calibration.duration_s,
            calibration_mean_power_w=self.calibration.mean_power_w,
            calibration_j=self.calibration.energy,
            cal_base_temp_c=self.cal_base_temp,
            cal_base_time_s=self.cal_base_time,
            cal_base_age_s=self.cal_base_age_s,
            cal_peak_temp_c=self.cal_peak_temp,
            compensation_j=self.compensation.energy,
            temperature_step_c=self.temperature_step,
            baseline_ready=self.baseline_ready(),
            next_batch_ready=self.next_batch_ready(),
            plateau_ready=self.plateau_ready(),
            cal_plateau_ready=self.phase == 'calibrating_afterheat' and self.cal_plateau_ready(),
            result=self.result
        )
