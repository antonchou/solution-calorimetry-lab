import csv
import io
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, model_validator


Mass = Annotated[float, Field(ge=0.001, le=10000, allow_inf_nan=False, strict=True)]


class DissolutionSample(BaseModel):
    solute: str = Field(min_length=1, max_length=80)
    mass_g: float = Field(ge=0.001, le=10000, allow_inf_nan=False)
    molar_mass_g_mol: float = Field(ge=0.001, le=10000, allow_inf_nan=False)
    solvent_volume_ml: float | None = Field(default=None, ge=1.0, le=50000, allow_inf_nan=False)
    baseline_c: float | None = Field(default=None, ge=-10, le=100, allow_inf_nan=False, strict=True)
    batch_masses_g: list[Mass] | None = Field(default=None, min_length=1, max_length=100)
    cal_target_rise_c: float | None = Field(default=None, ge=0.35, le=10, allow_inf_nan=False, strict=True)

    @model_validator(mode='after')
    def check_plan(self):
        if self.baseline_c is None and self.batch_masses_g is None and self.cal_target_rise_c is None:
            return self  # Backwards compatibility with the original API.
        if self.baseline_c is None or not self.batch_masses_g:
            raise ValueError('请同时填写实际基准温度和加样计划。')
        if self.batch_masses_g[0] != self.mass_g:
            raise ValueError('第一份质量与加样计划不一致。')
        return self


class SessionRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    notes: str = Field(default='', max_length=2000)
    dissolution: DissolutionSample | None = None


class DissolutionAction(BaseModel):
    action: Literal[
        'arm_heating',
        'next_batch',
        'confirm_addition',
        'confirm_peak',
        'arm_calibration',
        'confirm_cal_peak',
        'demo_switch'
    ]
    mass_g: float | None = Field(default=None, ge=0.001, le=10000, allow_inf_nan=False)
    solute: str | None = Field(default=None, max_length=80)
    molar_mass_g_mol: float | None = Field(default=None, ge=0.001, le=10000, allow_inf_nan=False)
    expected_batch: int | None = Field(default=None, ge=1, le=1000)


class CalibrationPoint(BaseModel):
    probe_c: float = Field(ge=-10, le=100, allow_inf_nan=False)
    reference_c: float = Field(ge=-10, le=100, allow_inf_nan=False)


class MeasurementSettings(BaseModel):
    wire_resistance_ohms: float = Field(default=0, ge=0, le=10, allow_inf_nan=False)
    temperature_points: list[CalibrationPoint] = Field(default_factory=list, max_length=50)
    reference_name: str = Field(default='', max_length=200)


def create_app(monitor):
    @asynccontextmanager
    async def lifespan(app):
        monitor.start()
        yield
        monitor.close()

    app = FastAPI(title='加热实验监测平台', lifespan=lifespan, docs_url=None, redoc_url=None)
    static = Path(__file__).parent / 'static'

    @app.middleware('http')
    async def same_origin(request: Request, call_next):
        origin = request.headers.get('origin')
        if request.method in ('POST', 'PUT', 'DELETE', 'PATCH'):
            if origin and (urlsplit(origin).netloc.lower() != request.headers.get('host', '').lower()
                           or urlsplit(origin).scheme != request.url.scheme):
                return JSONResponse({'detail': '不接受跨站写请求'}, status_code=403)
        response = await call_next(request)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.get('/api/status')
    def status():
        result = monitor.status()
        result['ports'] = monitor.cached_ports()
        return result

    @app.put('/api/measurement-settings')
    def measurement_settings(body: MeasurementSettings):
        try:
            return monitor.configure_measurement(body.model_dump())
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @app.get('/api/live')
    def live():
        with monitor.lock:
            return {'status': monitor.status(), 'samples': list(monitor.samples)}

    @app.get('/api/sessions')
    def sessions():
        with monitor.lock:
            return {'sessions': monitor.store.sessions()}

    @app.post('/api/sessions')
    def begin(body: SessionRequest):
        if not body.name.strip():
            raise HTTPException(422, '实验名称不能为空')
        try:
            return monitor.begin(body.name.strip(), body.notes,
                                 body.dissolution.model_dump() if body.dissolution else None)
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @app.post('/api/sessions/stop')
    def finish():
        try:
            return monitor.finish()
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @app.get('/api/sessions/{sid}')
    def detail(sid: int):
        with monitor.lock:
            result = monitor.store.detail(sid)
        if result is None:
            raise HTTPException(404, '记录不存在')
        return result

    @app.post('/api/sessions/{sid}/dissolution')
    def dissolution_action(sid: int, body: DissolutionAction):
        try:
            return monitor.dissolution_action(sid, body.action, body.model_dump(exclude={'action'}, exclude_none=True))
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @app.get('/api/sessions/{sid}/batches.csv')
    def export_batches(sid: int):
        with monitor.lock:
            run = monitor.store.dissolution(sid)
        if not run or not run.get('batch_masses_g'):
            raise HTTPException(404, '本记录没有连续加样计划。')
        result = run.get('result') or {}
        rows = result.get('batches') or run['batches']
        fields = ['batch_index', 'mass_g', 'cum_mass_g', 'added_at_s', 'addition_delay_s',
                  'addition_delay_j', 'minimum_c', 'return_time_s', 'duration_s',
                  'compensation_j', 'cum_compensation_j', 'dissolution_j', 'cum_dissolution_j',
                  'molar_kj_mol', 'cum_molar_kj_mol', 'baseline_c', 'initial_temperature_c',
                  'cutoff_delay_s', 'cutoff_delay_j', 'k_j_per_k', 'common_correction_j', 'quality_flags']
        output = io.StringIO(newline='')
        output.write('\ufeff')
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        for row in rows:
            writer.writerow(dict(row, baseline_c=run['baseline_c'], initial_temperature_c=run['initial_temperature_c'],
                                 cutoff_delay_s=run['cutoff_delay_s'], cutoff_delay_j=run['cutoff_delay_j'],
                                 k_j_per_k=result.get('k_j_per_k'), common_correction_j=result.get('afterheat_j'),
                                 quality_flags='|'.join(row.get('quality_flags', []))))
        return Response(output.getvalue(), media_type='text/csv; charset=utf-8',
                        headers={'Content-Disposition': f'attachment; filename="heater-batches-{sid}.csv"'})

    @app.get('/api/sessions/{sid}/export.csv')
    def export(sid: int):
        with monitor.lock:
            session = monitor.store.session(sid)
            if session is None:
                raise HTTPException(404, '记录不存在')
            rows = monitor.store.export_rows(sid)
            dissolution = monitor.store.dissolution(sid)
        fields = ['session_id', 'received_at', 'stream_id', 'seq', 'sample_ticks_ms',
                  'elapsed_s', 'window_ms', 'source_voltage_v', 'shunt_voltage_v',
                  'heater_voltage_v', 'current_a', 'power_w', 'energy_j', 'energy_wh',
                  'device_heater_voltage_v', 'device_power_w', 'wire_resistance_ohms',
                  'wire_voltage_v', 'wire_power_w', 'electrical_correction_status',
                  'current_squared_mean_a2', 'temperature_c', 'temperature_raw_c',
                  'temperature_calibrated_c', 'temperature_estimate_c',
                  'temperature_calibration_status', 'temperature_fit_status',
                  'temperature_new_sample', 'temperature_fit_points',
                  'temperature_sample_ticks_ms', 'temperature_sensor_id',
                  'temperature_valid', 'temperature_age_ms',
                  'integrated_time_s', 'missing_time_s',
                  'session_energy_j', 'session_integrated_time_s', 'session_missing_time_s',
                  'valid', 'device_valid', 'quality_flags', 'host_flags', 'sensor_flags',
                  'interval_continuous', 'dissolution_phase', 'dissolution_compensation_j',
                  'dissolution_summary_json', 'metadata_json', 'raw_json']
        output = io.StringIO(newline='')
        output.write('\ufeff')
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        for index, (frame, raw) in enumerate(rows):
            record = dict(frame, raw_json=raw, metadata_json=session['metadata_json'])
            if dissolution is not None and index == len(rows) - 1:
                record['dissolution_summary_json'] = json.dumps(dissolution, ensure_ascii=False)
            for key in ('quality_flags', 'host_flags', 'sensor_flags'):
                record[key] = json.dumps(record.get(key, []), ensure_ascii=False)
            writer.writerow(record)
        return Response(output.getvalue(), media_type='text/csv; charset=utf-8',
                        headers={'Content-Disposition': f'attachment; filename="heater-session-{sid}.csv"'})

    @app.get('/')
    def index():
        return FileResponse(static / 'index.html')

    @app.get('/guide')
    def guide():
        return FileResponse(static / 'dissolution-guide.html')

    app.mount('/static', StaticFiles(directory=static), name='static')
    return app
