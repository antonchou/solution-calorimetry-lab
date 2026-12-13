import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def parse_line(text):
    text = text.strip()
    if not text.startswith('{'):
        return None
    def reject_constant(value):
        raise ValueError('Non-finite JSON number: ' + value)
    data = json.loads(text, parse_constant=reject_constant)
    if not isinstance(data, dict):
        raise ValueError('Expected a JSON object')
    if 'event' in data:
        return data
    for key in ('seq', 'sample_ticks_ms' if 'sample_ticks_ms' in data else 'ticks_ms'):
        if type(data.get(key)) is not int or data[key] < 0:
            raise ValueError('Missing or invalid ' + key)
    if type(data.get('valid')) is not bool:
        raise ValueError('valid must be boolean')
    for key in ('source_voltage_v', 'shunt_voltage_v', 'heater_voltage_v',
                'current_a', 'power_w'):
        if key not in data:
            raise ValueError('Missing ' + key)
    for key in ('source_voltage_v', 'shunt_voltage_v', 'heater_voltage_v',
                'current_a', 'power_w', 'energy_j', 'energy_wh',
                'temperature_age_ms', 'current_squared_mean_a2', 'integrated_time_s', 'missing_time_s', 'window_ms'):
        value = data.get(key)
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
            raise ValueError('Invalid number: ' + key)
    if 'temperature_c' in data:
        value = data['temperature_c']
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
            raise ValueError('Invalid number: temperature_c')
        if 'temperature_valid' not in data:
            data['temperature_valid'] = value is not None
    for key in ('temperature_sample_ticks_ms', 'temperature_sample_seq'):
        if key in data and data[key] is not None and (type(data[key]) is not int or data[key] < 0):
            raise ValueError('Invalid ' + key)
    sensor_id = data.get('temperature_sensor_id')
    if sensor_id is not None and (not isinstance(sensor_id, str) or len(sensor_id) > 64):
        raise ValueError('Invalid temperature_sensor_id')
    temperature_valid = data.get('temperature_valid')
    if temperature_valid is not None and type(temperature_valid) is not bool:
        raise ValueError('temperature_valid must be boolean')
    sensor_flags = data.get('sensor_flags')
    if sensor_flags is None:
        sensor_flags = []
    if not isinstance(sensor_flags, list) or not all(isinstance(x, str) for x in sensor_flags):
        raise ValueError('sensor_flags must be a list of strings')
    data['sensor_flags'] = sensor_flags
    flags = data.get('quality_flags')
    if flags is None:
        flags = []
    if not isinstance(flags, list) or not all(isinstance(x, str) for x in flags):
        raise ValueError('quality_flags must be a list of strings')
    data['quality_flags'] = flags
    data.setdefault('sample_ticks_ms', data.get('ticks_ms'))
    return data


class Integrator:
    def __init__(self, max_gap_s=2.0):
        self.max_gap_s = max_gap_s
        self.last_time = None
        self.last_power = None
        self.energy = self.integrated = self.missing = 0.0

    def push(self, frame, elapsed_s, continuous=True):
        power = frame.get('power_w')
        good = (frame.get('valid') is True and not frame.get('quality_flags')
                and type(power) in (float, int) and math.isfinite(power) and power >= 0)
        if self.last_time is not None:
            dt = elapsed_s - self.last_time
            if dt > 0:
                if continuous and dt <= self.max_gap_s and good and self.last_power is not None:
                    self.energy += (power + self.last_power) * 0.5 * dt
                    self.integrated += dt
                else:
                    self.missing += dt
        self.last_time = elapsed_s
        self.last_power = power if good else None
        return {'session_energy_j': self.energy,
                'session_integrated_time_s': self.integrated,
                'session_missing_time_s': self.missing}


class Store:
    """Called under the monitor lock; each sample and totals commit atomically."""
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS sessions (
          id INTEGER PRIMARY KEY, name TEXT NOT NULL, notes TEXT NOT NULL,
          started_at TEXT NOT NULL, ended_at TEXT, status TEXT NOT NULL,
          sample_count INTEGER NOT NULL DEFAULT 0, energy_j REAL NOT NULL DEFAULT 0,
          integrated_time_s REAL NOT NULL DEFAULT 0, missing_time_s REAL NOT NULL DEFAULT 0,
          metadata_json TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS samples (
          id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL,
          elapsed_s REAL NOT NULL, valid INTEGER NOT NULL,
          voltage REAL, current REAL, power REAL,
          payload TEXT NOT NULL, raw_json TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_samples_session ON samples(session_id,id);
        CREATE TABLE IF NOT EXISTS dissolution_runs (
          session_id INTEGER PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS events (
          id INTEGER PRIMARY KEY, received_at TEXT NOT NULL, session_id INTEGER,
          event_json TEXT NOT NULL);
        ''')
        self.db.execute("UPDATE sessions SET status='interrupted', ended_at=? WHERE status='recording'", (utc_now(),))
        self.db.commit()

    def settings(self):
        row = self.db.execute('SELECT payload FROM settings WHERE id=1').fetchone()
        return json.loads(row[0]) if row else {
            'wire_resistance_ohms': 0.0, 'temperature_points': [],
            'reference_name': '', 'temperature_sensor_id': None}

    def save_settings(self, settings):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO settings(id,payload) VALUES(1,?)',
                            (json.dumps(settings, ensure_ascii=False),))

    def begin(self, name, notes, metadata, dissolution=None):
        with self.db:
            cursor = self.db.execute('INSERT INTO sessions(name,notes,started_at,status,metadata_json) VALUES(?,?,?,?,?)',
                (name, notes, utc_now(), 'recording', json.dumps(metadata, ensure_ascii=False)))
            if dissolution is not None:
                self.save_dissolution(cursor.lastrowid, dissolution)
            return cursor.lastrowid

    def save_dissolution(self, session_id, snapshot):
        self.db.execute('INSERT OR REPLACE INTO dissolution_runs(session_id,payload) VALUES(?,?)',
                        (session_id, json.dumps(snapshot, ensure_ascii=False)))

    def dissolution(self, session_id):
        row = self.db.execute('SELECT payload FROM dissolution_runs WHERE session_id=?', (session_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def finish(self, session_id, status='completed'):
        with self.db:
            self.db.execute('UPDATE sessions SET status=?,ended_at=? WHERE id=?', (status, utc_now(), session_id))

    def session(self, session_id):
        row = self.db.execute('SELECT * FROM sessions WHERE id=?', (session_id,)).fetchone()
        return dict(row) if row else None

    def sessions(self):
        return [dict(r) for r in self.db.execute('SELECT * FROM sessions ORDER BY id DESC')]

    def append(self, session_id, frame, raw, dissolution=None):
        with self.db:
            self.db.execute('INSERT INTO samples(session_id,elapsed_s,valid,voltage,current,power,payload,raw_json) VALUES(?,?,?,?,?,?,?,?)',
                (session_id, frame['elapsed_s'], int(frame['valid']), frame.get('heater_voltage_v'),
                 frame.get('current_a'), frame.get('power_w'), json.dumps(frame, ensure_ascii=False), raw))
            self.db.execute('UPDATE sessions SET sample_count=sample_count+1,energy_j=?,integrated_time_s=?,missing_time_s=? WHERE id=?',
                (frame['session_energy_j'], frame['session_integrated_time_s'], frame['session_missing_time_s'], session_id))
            if dissolution is not None:
                self.save_dissolution(session_id, dissolution)

    def event(self, session_id, event):
        with self.db:
            self.db.execute('INSERT INTO events(received_at,session_id,event_json) VALUES(?,?,?)',
                            (utc_now(), session_id, json.dumps(event, ensure_ascii=False)))

    def detail(self, session_id):
        session = self.session(session_id)
        if session is None:
            return None
        rows = self.db.execute('SELECT elapsed_s,valid,voltage,current,power,payload FROM samples WHERE session_id=? ORDER BY id', (session_id,))
        count = invalid = 0
        end = 0.0
        metrics = {key: [] for key in ('voltage', 'current', 'power')}
        temperatures = []
        raw_temperatures = []
        calibrated_temperatures = []
        # Statistics use every stored sample; only the returned chart is thinned.
        chart = []
        stride = max(1, math.ceil(session['sample_count'] / 5000))
        last = None
        previous_valid = None
        for row in rows:
            end = row['elapsed_s']
            is_valid = bool(row['valid'])
            invalid += not is_valid
            payload = json.loads(row['payload'])
            for key in metrics:
                value = payload.get('heater_voltage_v') if key == 'voltage' else row[key]
                if is_valid and value is not None:
                    metrics[key].append(value)
            if payload.get('temperature_valid') is True and payload.get('temperature_new_sample', True):
                for values, key in ((temperatures, 'temperature_estimate_c'),
                                    (raw_temperatures, 'temperature_raw_c'),
                                    (calibrated_temperatures, 'temperature_calibrated_c')):
                    temperature = payload.get(key, payload.get('temperature_c'))
                    if type(temperature) in (int, float) and math.isfinite(temperature):
                        values.append(temperature)
            last = payload
            if count % stride == 0 or previous_valid != is_valid or last.get('interval_continuous') is False:
                chart.append(last)
            previous_valid = is_valid
            count += 1
        if last is not None and (not chart or chart[-1] != last):
            chart.append(last)
        def describe(values):
            if not values:
                return {'mean': None, 'min': None, 'max': None, 'std': None}
            mean = math.fsum(values) / len(values)
            std = math.sqrt(math.fsum((x - mean) ** 2 for x in values) / len(values))
            return {'mean': mean, 'min': min(values), 'max': max(values), 'std': std}
        total = session['integrated_time_s'] + session['missing_time_s']
        summary = {'sample_count': count, 'valid_count': count - invalid,
                   'invalid_count': invalid, 'energy_j': session['energy_j'],
                   'integrated_time_s': session['integrated_time_s'],
                   'missing_time_s': session['missing_time_s'], 'duration_s': end,
                   'coverage_ratio': session['integrated_time_s'] / total if total else None,
                   'statistics_method': 'valid_frame_arithmetic_mean_population_std'}
        summary.update({key: describe(values) for key, values in metrics.items()})
        summary['temperature'] = describe(temperatures)
        summary['temperature_raw'] = describe(raw_temperatures)
        summary['temperature_calibrated'] = describe(calibrated_temperatures)
        summary['temperature_sample_count'] = len(temperatures)
        return {'session': session, 'summary': summary, 'samples': chart, 'dissolution': self.dissolution(session_id),
                'chart_thinned': stride > 1}

    def export_rows(self, session_id):
        return [(json.loads(r['payload']), r['raw_json']) for r in self.db.execute(
            'SELECT payload,raw_json FROM samples WHERE session_id=? ORDER BY id', (session_id,))]

    def close(self):
        self.db.close()
