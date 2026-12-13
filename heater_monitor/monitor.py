import json
import math
import os
import sqlite3
import threading
import time
from collections import deque
from pathlib import Path

from .core import Integrator, Store, parse_line, utc_now
from .dissolution import DissolutionRun
from .measurement import TemperatureProcessor, correct_electrical, fit_temperature


class Monitor:
    def __init__(self, mode='demo', db_path='data/monitor.sqlite3', port=None,
                 baud=115200, replay=None, max_gap_s=2.0, ticks_period=1073741824):
        self.mode, self.port, self.baud, self.replay = mode, port, baud, replay
        self.max_gap_s, self.ticks_period = max_gap_s, ticks_period
        self.lock = threading.RLock()
        self.store = Store(db_path)
        self.settings = self.store.settings()
        self.settings.setdefault('environment_k_j_per_k', None)
        self.settings.setdefault('environment_volume_ml', 200.0)
        self.settings.setdefault('environment_k_source', None)
        self.temperature = TemperatureProcessor(self.settings, ticks_period)
        self.samples = deque(maxlen=900)
        self.latest = None
        self.connection, self.message = 'waiting', '等待设备数据'
        self.active_id = None
        self.session_origin = None
        self.integrator = None
        self.dissolution = None
        self.demo_power = False
        self.stream_id = 0
        self.previous = None
        self.last_received = None
        self.pending_break = True
        self.monitor_time = 0.0
        self.device_config = {}
        self.stop_event = threading.Event()
        self.thread = None
        self._ports_cache = []
        self._ports_ts = 0.0

    def cached_ports(self):
        now = time.monotonic()
        if now - self._ports_ts > 4.0:
            self._ports_ts = now
            try:
                from serial.tools import list_ports
                self._ports_cache = [{'device': p.device, 'description': p.description} for p in list_ports.comports()]
            except Exception:
                pass
        return self._ports_cache

    def start(self):
        if self.mode != 'manual':
            self.thread = threading.Thread(target=self._run, daemon=True, name='telemetry-reader')
            self.thread.start()

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=4)
        with self.lock:
            if self.active_id:
                self.store.finish(self.active_id, 'interrupted')
                self.active_id = None
            self.store.close()

    def note(self, message, state=None, broken=False):
        with self.lock:
            self.message = message
            if state:
                self.connection = state
            if broken:
                self.pending_break = True

    def status(self):
        with self.lock:
            state, message = self.connection, self.message
            if state == 'connected' and self.last_received is not None and time.monotonic() - self.last_received > 3:
                state, message = 'waiting', '超过 3 秒没有新数据；当前读数已过期'
            return {'mode': self.mode, 'connection': state, 'message': message,
                    'latest': self.latest,
                    'settings': self.settings,
                    'temperature_calibration': self.temperature.calibration,
                    'dissolution': self.dissolution.snapshot() if self.dissolution else None,
                    'active': self.store.session(self.active_id) if self.active_id else None,
                    'ports': [], 'device_config': self.device_config,
                    'max_gap_s': self.max_gap_s, 'ticks_period': self.ticks_period}

    def configure_measurement(self, values):
        with self.lock:
            if self.active_id is not None:
                raise ValueError('请先结束本次记录，校准参数将用于下一次实验。')
            resistance = values['wire_resistance_ohms']
            if not math.isfinite(resistance) or not 0 <= resistance <= 10:
                raise ValueError('导线总电阻须为 0 至 10 Ω 范围内的有限数值。')
            points = values['temperature_points']
            calibration = fit_temperature(points)
            sensor_id = (self.latest or {}).get('temperature_sensor_id')
            same_calibration = (points == self.settings.get('temperature_points')
                                and values['reference_name'] == self.settings.get('reference_name'))
            if calibration and same_calibration:
                sensor_id = self.settings.get('temperature_sensor_id')
            if calibration and (not sensor_id or not values['reference_name'].strip()):
                raise ValueError('温度校准需要参考仪器名称及配套固件上报的探头编号。')
            if calibration and (self.connection != 'connected' or self.last_received is None
                                or time.monotonic() - self.last_received > 3):
                raise ValueError('请在探头连接且实时数据正常时保存温度校准。')
            if calibration and not same_calibration and (self.latest or {}).get('temperature_valid') is not True:
                raise ValueError('请等待探头输出有效温度后保存校准。')
            env_k = values.get('environment_k_j_per_k')
            if env_k is None:
                k_source = None
            elif env_k != self.settings.get('environment_k_j_per_k') or values.get('environment_volume_ml') != self.settings.get('environment_volume_ml'):
                k_source = 'manual_setting'
            else:
                k_source = self.settings.get('environment_k_source')
            settings = dict(values, temperature_sensor_id=sensor_id if calibration else None,
                            environment_k_source=k_source, updated_at=utc_now())
            processor = TemperatureProcessor(settings, self.ticks_period)
            self.store.save_settings(settings)
            self.settings, self.temperature = settings, processor
            self.pending_break = True
            self.latest = None
            return {'settings': settings, 'temperature_calibration': calibration}

    def begin(self, name, notes, sample=None):
        with self.lock:
            if self.active_id:
                raise ValueError('已有实验正在记录，请先停止当前记录。')
            if self.latest is None or self.last_received is None or time.monotonic() - self.last_received > 3 or self.connection != 'connected':
                raise ValueError('尚无新鲜的设备数据，请先确认串口连接和 ESP32 程序运行。')
            run = None
            if sample is not None:
                if self.mode == 'replay':
                    raise ValueError('请用实时串口或演示模式完成分步实验。')
                if sample.get('fixed_k_j_per_k') is not None:
                    saved_k = self.settings.get('environment_k_j_per_k')
                    saved_src = self.settings.get('environment_k_source')
                    saved_vol = self.settings.get('environment_volume_ml')
                    req_vol = sample.get('solvent_volume_ml', 200.0)
                    using_saved = saved_k is not None and abs(float(sample['fixed_k_j_per_k']) - float(saved_k)) <= 1e-3
                    if using_saved and saved_src == 'demo' and self.mode == 'serial':
                        raise ValueError('已保存的 K 值来自演示模式，不可直接用于实测，请现场标定或手动输入实测 K 值。')
                    if using_saved and saved_vol is not None and abs(float(req_vol) - float(saved_vol)) > 0.5 and not sample.get('confirm_cross_volume'):
                        raise ValueError(f'当前溶剂容积（{req_vol:g} mL）与已标定环境 K 的容积（{float(saved_vol):g} mL）不一致，请现场重新标定或明确确认跨容积复用。')
                bits = self.device_config.get('temperature_resolution_bits', 12)
                step = 2.0 ** (8 - bits) if bits in (9, 10, 11, 12) else 0.0625
                run = DissolutionRun(sample, self.max_gap_s, self.ticks_period, step)
            self.active_id = self.store.begin(name, notes, {
                'mode': self.mode, 'port': self.port, 'baud': self.baud,
                'device_config': self.device_config,
                'wire_loss_corrected': self.settings['wire_resistance_ohms'] > 0,
                'power_boundary': 'heater_with_configured_wire_correction',
                'measurement_settings': self.settings,
                'temperature_calibration': self.temperature.calibration,
                'temperature_method': 'causal_local_linear_5_unique_samples',
                'integration': 'trapezoid_valid_adjacent_frames_v1',
                'max_gap_s': self.max_gap_s, 'ticks_period': self.ticks_period},
                run.snapshot() if run else None)
            self.dissolution = run
            self.demo_power = False
            self.session_origin = None
            self.integrator = Integrator(self.max_gap_s)
            return self.store.session(self.active_id)

    def finish(self):
        with self.lock:
            if self.active_id is None:
                raise ValueError('没有正在记录的实验。')
            sid = self.active_id
            # Auto-persist calibrated K only for non-demo/non-replay runs when equilibrium calibration succeeds
            if self.mode not in ('demo', 'replay') and self.dissolution and self.dissolution.result and self.dissolution.result.get('k_j_per_k'):
                res = self.dissolution.result
                if res.get('k_method') == 'equilibrium_total_heat':
                    self.settings['environment_k_j_per_k'] = round(res['k_j_per_k'], 3)
                    self.settings['environment_volume_ml'] = res.get('solvent_volume_ml', 200.0)
                    self.settings['environment_k_source'] = self.mode
                    self.settings['environment_k_updated_at'] = utc_now()
                    self.store.save_settings(self.settings)
            self.store.finish(sid)
            self.active_id = None
            self.dissolution = None
            self.demo_power = False
            return self.store.session(sid)

    def dissolution_action(self, session_id, action, extra=None):
        with self.lock:
            if self.dissolution is None or self.active_id != session_id:
                raise ValueError('这次溶解热实验已结束或尚未开始。')
            if (self.connection != 'connected' or self.last_received is None
                    or time.monotonic() - self.last_received > 3 or self.session_origin is None):
                raise ValueError('请等待设备的新数据。')
            if action == 'demo_switch':
                if self.mode != 'demo' or self.dissolution.phase not in (
                        'await_heating', 'heating', 'await_calibration', 'calibrating'):
                    raise ValueError('请先准备相应的加热阶段。')
                self.demo_power = not self.demo_power
            else:
                self.dissolution.action(action, self.monitor_time - self.session_origin, extra)
            snapshot = self.dissolution.snapshot()
            with self.store.db:
                self.store.save_dissolution(session_id, snapshot)
            return snapshot

    def ingest(self, line):
        try:
            frame = parse_line(line)
        except (ValueError, TypeError, OverflowError) as exc:
            self.note('忽略无法解析的数据：' + str(exc), broken=True)
            with self.lock:
                self.store.event(self.active_id, {'event': 'parse_error', 'message': str(exc), 'line': line[:4096]})
            return False
        if frame is None:
            return False
        now = time.monotonic()
        with self.lock:
            if 'event' in frame:
                self.store.event(self.active_id, frame)
                if frame['event'] == 'ready':
                    self.device_config = frame
                    self.pending_break = True
                    self.stream_id += 1
                    self.connection, self.message = 'waiting', '设备就绪，等待第一帧'
                elif frame['event'] in ('error', 'stopped'):
                    self.connection = 'disconnected'
                    self.message = '设备停止输出：' + str(frame.get('message', frame['event']))
                    self.pending_break = True
                return False
            previous = self.previous
            continuous = not self.pending_break
            extra_flags = []
            dt = 0.0
            if previous is not None:
                if frame['seq'] == previous['seq'] and not self.pending_break:
                    return False
                raw_delta = frame['sample_ticks_ms'] - previous['sample_ticks_ms']
                half = self.ticks_period // 2
                delta = ((raw_delta + half) % self.ticks_period - half) / 1000.0
                restarted = frame['seq'] <= previous['seq']
                if restarted or self.pending_break or delta <= 0:
                    dt = max(0.0, now - self.last_received)
                    continuous = False
                    self.stream_id += 1
                    extra_flags.append('STREAM_BREAK')
                else:
                    dt = delta
                    if frame['seq'] != previous['seq'] + 1:
                        continuous = False
                        extra_flags.append('SEQ_GAP')
                    if dt > self.max_gap_s:
                        continuous = False
                        extra_flags.append('TIME_GAP')
                self.monitor_time += dt
            frame['device_valid'] = frame['valid']
            frame['host_flags'] = extra_flags
            correct_electrical(frame, self.settings['wire_resistance_ohms'])
            self.temperature.process(frame, continuous)
            required = ('source_voltage_v', 'shunt_voltage_v', 'heater_voltage_v', 'current_a', 'power_w')
            if frame['valid'] and any(frame[k] is None for k in required):
                frame['quality_flags'].append('MISSING_MEASUREMENT')
            if frame['power_w'] is not None and frame['power_w'] < 0:
                frame['quality_flags'].append('NEGATIVE_POWER')
            frame['valid'] = bool(frame['valid'] and not frame['quality_flags'])
            frame.update(received_at=utc_now(), monitor_s=self.monitor_time,
                         stream_id=self.stream_id, interval_continuous=continuous)
            if self.active_id is not None:
                if self.session_origin is None:
                    self.session_origin = self.monitor_time
                frame['elapsed_s'] = self.monitor_time - self.session_origin
                frame.update(self.integrator.push(frame, frame['elapsed_s'], continuous=continuous))
                frame['session_id'] = self.active_id
                snapshot = None
                if self.dissolution:
                    self.dissolution.update(frame)
                    snapshot = self.dissolution.snapshot()
                    frame['dissolution_phase'] = snapshot['phase']
                    frame['dissolution_compensation_j'] = snapshot['compensation_j']
                self.store.append(self.active_id, frame, line, snapshot)
            self.latest = frame
            self.samples.append(frame)
            self.previous = frame
            self.last_received = now
            self.pending_break = False
            self.connection = 'connected'
            self.message = ('模拟数据 · 非真实实验' if self.mode == 'demo' else
                            '文件回放 · 非实时硬件' if self.mode == 'replay' else '正在接收 ESP32 数据')
            return True

    def _run(self):
        try:
            if self.mode == 'demo':
                self._demo()
            elif self.mode == 'replay':
                self._replay()
            else:
                self._serial()
        except Exception as exc:
            self.note('采集停止：' + str(exc), 'disconnected', True)

    def _demo(self):
        self.ingest(json.dumps({'event': 'ready', 'shunt_ohms': 0.1, 'divider_ratio': 5.0,
                                'temperature_resolution_bits': 12, 'buffer_on': False, 'demo': True}))
        seq, energy = 0, 0.0
        temperature = 25.0
        off_start = cal_base = cal_off_start = None
        last_batch_count = 1
        batch_drop_t = None
        while not self.stop_event.is_set():
            t = seq * 0.3
            source = 5 + 0.03 * math.sin(t / 7)
            current = 0.61 + 0.008 * math.sin(t / 11)
            with self.lock:
                run = self.dissolution
                if run is None:
                    temperature = 25 + .6 * math.sin((seq // 3) * .9 / 30)
                    off_start = cal_base = cal_off_start = batch_drop_t = None
                    last_batch_count = 1
                else:
                    phase = run.phase
                    source, current = (5.0, 2.0) if self.demo_power else (0.0, 0.0)
                    if len(run.batches) != last_batch_count:
                        last_batch_count = len(run.batches)
                        batch_drop_t = self.monitor_time
                    if phase in ('baseline', 'await_heating'):
                        temperature = 25.0
                    elif phase == 'heating' and self.demo_power:
                        if batch_drop_t is not None:
                            dt_b = self.monitor_time - batch_drop_t
                            temperature = max(24.6, 25.0 - dt_b * 0.08) if dt_b < 5 else 24.6 + (dt_b - 5) * 0.025
                        else:
                            seconds = self.monitor_time - self.session_origin - run.compensation.start
                            temperature = max(24.5, 25 - seconds / 10) if seconds < 10 else 24.5 + (seconds - 10) / 30
                    elif phase == 'afterheat':
                        if off_start is None:
                            off_start = self.monitor_time
                        seconds = self.monitor_time - off_start
                        temperature = min(25.13, 25.0 + seconds * 0.020) - max(0, seconds - 8) * 0.015
                    elif phase == 'await_calibration':
                        cal_base = temperature
                        cal_off_start = None
                    elif phase == 'calibrating' and self.demo_power:
                        seconds = self.monitor_time - self.session_origin - run.calibration.start
                        temperature = (cal_base or 25.0) + max(0.0, seconds - 2.0) * 0.011
                    elif phase == 'calibrating_afterheat':
                        if cal_off_start is None:
                            cal_off_start = self.monitor_time
                            cal_base = temperature
                        seconds = self.monitor_time - cal_off_start
                        # Residual heat continues to push temperature up for ~7s before settling
                        temperature = min((cal_base or 25.4) + 0.08, (cal_base or 25.4) + seconds * 0.015) - max(0, seconds - 7) * 0.012
            shunt = current * 0.1
            power = (source - shunt) * current
            if seq:
                energy += power * 0.3
            frame = {'seq': seq, 'ticks_ms': seq * 300 + 100, 'sample_ticks_ms': seq * 300,
                     'window_ms': 239, 'pairs': 4, 'source_voltage_v': source,
                     'shunt_voltage_v': shunt, 'heater_voltage_v': source - shunt,
                     'current_a': current, 'power_w': power, 'valid': True,
                     'quality_flags': [], 'energy_j': energy, 'energy_wh': energy / 3600,
                     'integrated_time_s': t, 'missing_time_s': 0.0,
                     'current_squared_mean_a2': current * current,
                     'temperature_c': round(temperature * 16) / 16,
                     'temperature_valid': True, 'temperature_sensor_id': 'demo-probe',
                     'temperature_sample_ticks_ms': (seq // 3) * 900,
                     'temperature_age_ms': seq * 300 + 100 - (seq // 3) * 900}
            self.ingest(json.dumps(frame))
            seq += 1
            self.stop_event.wait(0.3)

    def _replay(self):
        previous_ticks = None
        with Path(self.replay).open(encoding='utf-8-sig') as handle:
            for line in handle:
                if self.stop_event.is_set():
                    return
                try:
                    parsed = parse_line(line)
                except ValueError:
                    parsed = None
                if parsed and 'seq' in parsed:
                    ticks = parsed['sample_ticks_ms']
                    if previous_ticks is not None:
                        half = self.ticks_period // 2
                        dt = ((ticks - previous_ticks + half) % self.ticks_period - half) / 1000.0
                        if self.stop_event.wait(min(max(dt, 0.0), 5.0)):
                            return
                    previous_ticks = ticks
                self.ingest(line)
        self.note('回放结束；可停止记录并导出结果', 'finished', True)

    def _serial(self):
        import serial
        while not self.stop_event.is_set():
            handle = None
            try:
                handle = serial.Serial(port=None, baudrate=self.baud, timeout=0.3,
                                       exclusive=True if os.name == 'posix' else None)
                handle.dtr = False
                handle.rts = False
                handle.port = self.port
                handle.open()
                self.note('串口已打开，等待 ESP32 JSON 数据', 'waiting', True)
                buffer = bytearray()
                while not self.stop_event.is_set():
                    chunk = handle.read(min(max(handle.in_waiting, 1), 8192))
                    if not chunk:
                        continue
                    buffer.extend(chunk)
                    while b'\n' in buffer:
                        line, _, rest = buffer.partition(b'\n')
                        buffer = bytearray(rest)
                        self.ingest(line.decode('utf-8', errors='replace'))
                    if len(buffer) > 65536:
                        buffer.clear()
                        self.note('串口行超过长度限制，等待下一行', broken=True)
            except sqlite3.Error:
                raise
            except Exception as exc:
                self.note('串口连接中断，将重试：' + str(exc), 'disconnected', True)
            finally:
                if handle is not None:
                    handle.close()
            self.stop_event.wait(2)
