"""Planned additions, one uninterrupted compensation pulse and same-cup calibration."""
from collections import deque
from math import fsum
from statistics import median

from .dissolution import (DissolutionRun, MAX_TEMP_AGE_S, MIN_CAL_DURATION_S,
                          MIN_CAL_POWER_POINTS, MIN_CAL_TEMP_POINTS, TEMP_EPS_C,
                          TIME_EPS_S, heating_power)


class ContinuousRun(DissolutionRun):
    def __init__(self, sample, maximum_gap, ticks_period, temperature_step):
        super().__init__(sample, maximum_gap, ticks_period, temperature_step)
        self.plan = sample['batch_masses_g']
        self.baseline = sample['baseline_c']
        self.phase = 'await_heating'
        self.initial_temperature = None
        self.valid_temperature = False
        self.pending_addition = None
        self.pending_high = None
        self.previous_conversion = None
        self.measurement_flags = set()
        self.k_history = deque(maxlen=5)
        self.batches = [self._batch(1)]
        self._record_event(0, 'baseline', f'手填基准 {self.baseline:.3f}℃', self.baseline)

    def _batch(self, index):
        return dict(batch_index=index, solute=self.sample['solute'], mass_g=self.plan[index - 1],
                    cum_mass_g=fsum(self.plan[:index]), molar_mass_g_mol=self.sample['molar_mass_g_mol'],
                    compensation_j=0.0, duration_s=0.0, minimum_c=None, start_temp_c=None,
                    edge_bound_j=0.0, temp_valid_frames=0, temp_total_frames=0, max_temp_gap_s=0.0,
                    last_temp_seen_s=None, completed=False, added_at_s=None, return_time_s=None,
                    cum_compensation_j=None, addition_delay_s=None, addition_delay_j=None)

    @property
    def tolerance(self):
        return max(0.05, 1.5 * self.temperature_step) + TEMP_EPS_C

    def _fresh(self):
        return (self.valid_temperature and self.last_t is not None and self._last_elapsed is not None
                and -TIME_EPS_S <= self._last_elapsed - self.last_t[0] <= MAX_TEMP_AGE_S)

    def _can_add(self):
        return bool(self.phase == 'heating' and self.pending_addition and self.last_power
                    and self.last_power > 0 and self._fresh())

    def _previous_totals(self):
        if len(self.batches) == 1:
            return 0.0, 0.0
        previous = self.batches[-2]
        return previous['return_time_s'], previous['cum_compensation_j']

    def action(self, action, elapsed, extra=None):
        if action in ('arm_heating', 'next_batch'):
            raise ValueError('连续加样已使用手填基准，请按计划确认加样。')
        if action == 'confirm_addition':
            if not self._can_add() or (extra or {}).get('expected_batch') != self.pending_addition:
                raise ValueError('请核对投料批号、通电状态和温度读数，勿重复确认。')
            index = self.pending_addition
            if index > 1:
                self.batches.append(self._batch(index))
            prev_time, prev_energy = self._previous_totals()
            current = self.batches[-1]
            temp = self.last_t[1]
            # The probe can register cooling before the operator confirms.
            # Only carry in the current conversion, never a completed dip.
            start = max(temp, self.pending_high)
            if start - self.baseline > self.tolerance:
                self.measurement_flags.add('addition_overshoot')
            current.update(added_at_s=elapsed, start_temp_c=start, minimum_c=temp,
                           confirmation_temp_c=temp,
                           addition_delay_s=elapsed - self.compensation.start - prev_time,
                           addition_delay_j=self.compensation.energy - prev_energy,
                           last_temp_seen_s=elapsed)
            self.batch_start_time = elapsed
            self.previous_conversion = (self.last_t if self.last_t[0] >= self.compensation.start + prev_time
                                        else None)
            self.minimum = temp if self.minimum is None else min(self.minimum, temp)
            self.pending_addition = None
            self._record_event(elapsed, 'batch', f'第{index}份已投 {current["mass_g"]:g} g', temp)
            self._update_compensation_totals()
            return
        super().action(action, elapsed, extra)
        if action == 'arm_calibration':
            self.k_history.clear()

    def next_batch_ready(self, elapsed=None):
        return False  # Legacy click-to-cut action is disabled for a fixed plan.

    def _observe_minimum(self, point):
        b = self.batches[-1]
        if self.pending_addition:
            self.pending_high = max(self.pending_high, point[1])
            return
        if b['completed'] or b['added_at_s'] is None or point[0] <= b['added_at_s']:
            return
        super()._observe_minimum(point)
        previous, self.previous_conversion = self.previous_conversion, point
        if previous is None or not self._drop_resolved(min(b['start_temp_c'], self.baseline), b['minimum_c']):
            return
        t0, v0 = previous
        t1, v1 = point
        if not (v0 < self.baseline - TEMP_EPS_C and v1 >= self.baseline - TEMP_EPS_C):
            return
        if t1 - t0 > MAX_TEMP_AGE_S + TIME_EPS_S:
            self.fail('回温穿越基准时温度缺测，无法可靠确定回温时间。请关电并保存记录。')
            return
        # Interpolate the zero crossing in sensor time, then integrate the
        # corresponding fraction of the actual power interval.
        crossing = min(t1, t0 + (self.baseline - v0) * (t1 - t0) / (v1 - v0))
        energy = self.compensation.energy_at(crossing)
        if energy is None:
            self.fail('无法匹配回温时刻的电功，请关电并保存记录。')
            return
        cumulative = crossing - self.compensation.start
        prev_time, prev_energy = self._previous_totals()
        b.update(completed=True, return_time_s=cumulative, return_at_s=crossing,
                 duration_s=cumulative - prev_time, compensation_j=energy - prev_energy,
                 cum_compensation_j=energy, return_temperature_c=v1)
        self._record_event(crossing, 'return', f'第{len(self.batches)}份回温', self.baseline)
        if len(self.batches) < len(self.plan):
            self.pending_addition = len(self.batches) + 1
            self.pending_high = v1

    def _update_compensation_totals(self):
        b = self.batches[-1]
        if not b['completed']:
            t, e = self._previous_totals()
            b['compensation_j'] = self.compensation.energy - e
            b['duration_s'] = self.compensation.duration_s - t
        # One physical pulse, so the two switch bounds also occur only once.
        b['edge_bound_j'] = self.compensation.edge_bound - fsum(
            other['edge_bound_j'] for other in self.batches[:-1])

    def _cutoff_delay(self):
        last = self.batches[-1]
        if self.off_time is None or len(self.batches) != len(self.plan) or not last['completed']:
            return None, None
        return (max(0.0, self.off_time - last['return_at_s']),
                max(0.0, self.compensation.energy - last['cum_compensation_j']))

    def _common_correction(self, heat, quality):
        _, extra_j = self._cutoff_delay()
        if extra_j is None:
            self.measurement_flags.add('return_not_recorded')
        elif heat is not None:
            # The peak includes the heat delivered while the operator
            # switched off. E_i already stops at the crossing; remove this
            # delay from the common correction to avoid subtracting it twice.
            heat -= extra_j
            if heat <= 0 or self.off_temp is None or abs(self.off_temp - self.baseline) > self.tolerance:
                self.measurement_flags.add('cutoff_delay_excessive')
        quality.extend(sorted(self.measurement_flags))
        return None if self.measurement_flags else heat

    def finish_with_k(self, k, **kwargs):
        super().finish_with_k(k, **kwargs)
        delay_s, delay_j = self._cutoff_delay()
        self.result.update(total_input_j=self.compensation.energy, cutoff_delay_j=delay_j,
                           cutoff_delay_s=delay_s, initial_temperature_c=self.initial_temperature)
        for row, batch in zip(self.result['batches'], self.batches):
            for key in ('return_time_s', 'return_at_s', 'duration_s', 'added_at_s', 'minimum_c',
                        'cum_compensation_j', 'addition_delay_s', 'addition_delay_j', 'start_temp_c',
                        'confirmation_temp_c'):
                row[key] = batch.get(key)

    def update(self, frame):
        phase = self.phase
        if phase in ('complete', 'failed'):
            return
        power = heating_power(frame)
        self.valid_temperature = bool(frame.get('temperature_valid'))
        if phase == 'await_heating':
            if not self.has_sensor:
                if power:
                    self.fail('未记录到通电前的关电帧。请先断电，取得有效读数后重新开始。')
                    return
                self.has_sensor, self.sensor_id = True, frame.get('temperature_sensor_id')
            if power and (self.compensation.last is None or self.initial_temperature is None
                          or frame['elapsed_s'] - self.last_t[0] > MAX_TEMP_AGE_S):
                self.fail('通电前缺少新鲜的起温读数，请断电后重新开始。')
                return
        previous_heating = self.last_cal_heating
        super().update(frame)
        if self.phase == 'failed':
            return
        if phase == 'await_heating':
            if power == 0 and self._fresh():
                self.initial_temperature = self.last_t[1]
            if self.phase == 'heating':
                if abs(self.initial_temperature - self.baseline) > self.tolerance:
                    self.measurement_flags.add('initial_temperature_mismatch')
                self.pending_addition = 1
                self.pending_high = max(self.initial_temperature, self.last_t[1])
        if phase == 'heating' and self.phase == 'afterheat':
            self.pending_addition = None
            if len(self.batches) < len(self.plan):
                self.fail('已在完成所有计划批次前断电，连续加热中断，请保存记录并重新实验。')
        if self.phase == 'calibrating' and self.last_cal_heating != previous_heating:
            estimate = self.live_k()
            if estimate is not None:
                self.k_history.append(estimate)

    def _notice(self, ready, cutoff, can_start):
        if self.phase == 'await_heating':
            if not can_start:
                return '请保持断电，等待新鲜的溶液温度和电流读数。'
            if abs(self.initial_temperature - self.baseline) > self.tolerance:
                return '实测起温与手填基准偏差过大，直接通电将无法定量。请核对温度或重建记录。'
            return '请开启加热电源，准备投第 1 份样品。'
        if self.phase == 'heating':
            if not self.last_power or not self._fresh():
                return '功率或温度数据暂不可用，请核对仪器状态。'
            if cutoff:
                return '末批已回到基准，请立即关闭加热电源。'
            if self.pending_addition:
                index = self.pending_addition
                return f'保持通电，立即投入第 {index} 份（{self.plan[index-1]:g} g）并确认。'
            if self.measurement_flags:
                return '起温或投样温度偏离基准，本轮无法定量，请核对记录。'
            return '保持通电，程序将在有效降温后首次回升至基准时自动记录。'
        if self.phase == 'calibrating':
            if self.calibration_gap:
                return '标定数据中断，请关闭加热电源，待稳定后重新标定。'
            if ready:
                return '已达到标定提醒条件，请关闭加热电源，等待余热峰值。'
        return None

    def snapshot(self):
        data = super().snapshot()
        fresh = self._fresh()
        can_start = (self.phase == 'await_heating' and self.last_power == 0 and fresh
                     and self.initial_temperature is not None)
        cutoff = (self.phase == 'heating' and len(self.batches) == len(self.plan)
                  and self.batches[-1]['completed'])
        minimum = max(0.35, 6 * self.temperature_step)
        target = max(minimum, self.sample.get('cal_target_rise_c') or 0)
        rise = None
        if self.cal_base_temp is not None and self.last_cal_heating is not None:
            rise = self.last_cal_heating[1] - self.cal_base_temp
        ready = bool(self.phase == 'calibrating' and self.last_power and fresh and not self.calibration_gap
                     and self.cal_base_locked and rise is not None and rise + TEMP_EPS_C >= target
                     and self.calibration.duration_s >= MIN_CAL_DURATION_S
                     and self.cal_power_samples >= MIN_CAL_POWER_POINTS
                     and self.cal_temp_samples >= MIN_CAL_TEMP_POINTS)
        delay_s, delay_j = self._cutoff_delay()
        spread = None
        if len(self.k_history) == self.k_history.maxlen and data['cal_live_k_j_per_k'] is not None:
            spread = 100 * (max(self.k_history) - min(self.k_history)) / median(self.k_history)
        data.update(batch_masses_g=self.plan, initial_temperature_c=self.initial_temperature,
                    relative_temp_c=self.last_t[1] - self.baseline if fresh else None,
                    power_on_ready=can_start, pending_addition=self.pending_addition,
                    addition_ready=self._can_add(), cutoff_ready=cutoff,
                    cutoff_delay_s=delay_s, cutoff_delay_j=delay_j,
                    calibration_ready=ready, cal_target_rise_c=target, cal_min_rise_c=minimum,
                    cal_rise_c=rise, cal_power_samples=self.cal_power_samples,
                    cal_temp_samples=self.cal_temp_samples, cal_k_spread_pct=spread,
                    notice=self._notice(ready, cutoff, can_start))
        return data
