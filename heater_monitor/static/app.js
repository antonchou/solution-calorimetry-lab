(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const state = {status: null, live: [], sessions: [], detail: null, selected: null, metric: "voltage", scope: "live", busy: false, detailRequest: 0, pollCount: 0, settingsLoaded: false, temperatureSeries: "temperature_estimate_c"};
  const specs = {
    voltage: {key: "heater_voltage_v", label: "加热棒电压", unit: "V", decimals: 3, color: "#376b92"},
    current: {key: "current_a", label: "加热棒电流", unit: "A", decimals: 4, color: "#2c8b83"},
    power: {key: "power_w", label: "加热棒功率", unit: "W", decimals: 3, color: "#dc7c3d"},
    temperature: {key: "temperature_estimate_c", label: "温度拟合估计", unit: "°C", decimals: 3, color: "#b45f7a"},
    energy: {key: "energy_j", label: "设备原始累计电能", unit: "J", decimals: 2, color: "#7a70a5"}
  };
  const finite = (value) => typeof value === "number" && Number.isFinite(value);
  const number = (value, digits = 2) => finite(value) ? value.toLocaleString("zh-CN", {minimumFractionDigits: digits, maximumFractionDigits: digits}) : "—";
  const shortDate = (value, timeOnly = false) => {
    const date = new Date(value);
    if (!value || !Number.isFinite(date.getTime())) return "—";
    return date.toLocaleString("zh-CN", timeOnly ? {hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false} : {month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false});
  };
  const text = (id, value) => { $(id).textContent = value; };
  const stale = () => {
    const received = Date.parse(state.status?.latest?.received_at || "");
    return !Number.isFinite(received) || Date.now() - received > 3000;
  };
  function showError(message) { text("error-banner", message || ""); $("error-banner").hidden = !message; }
  async function api(path, options = {}) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 8000);
    try {
      const response = await fetch(path, {...options, signal: controller.signal, cache: "no-store", headers: {"Content-Type": "application/json", ...(options.headers || {})}});
      const data = await response.json();
      if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : `请求失败（${response.status}）`);
      return data;
    } finally { clearTimeout(timeout); }
  }
  const dissolutionWarnings = {
    cutoff_away_from_baseline: "断电时的温度偏离基准，本次溶解热不出值。",
    dissolution_drop_unresolved: "没有记录到清楚的溶解降温，本次溶解热不出值。",
    afterheat_unresolved: "未测到高于基准的余温，余热和修正值待测。",
    afterheat_near_resolution: "余温不到两个测温步长，结果仅供参考。",
    nonpositive_corrected_heat: "余热修正大于或等于补偿电能，请核对实验数据。"
  };
  const dissolutionSteps = {
    baseline: "保持加热关闭，等温度稳定。",
    await_heating: "已记录基准温度。按实验流程加样和开始补偿加热。",
    heating: "补偿加热中。温度先降后升，回到基准温度时请关掉加热棒。",
    afterheat: "已检测到断电。继续观察余温，保持搅拌。",
    peak_ready: "已记录余温峰值。确认溶质已完全溶解，再准备标定。",
    await_calibration: "开始给同一杯溶液稳定加热，平台会自动记录。",
    calibrating: "正在估算本次 K 值，保持加热稳定。",
    complete: "计算已完成，可以保存本次记录。",
    failed: "本次数据不完整，可以结束并保存记录。"
  };
  function renderDissolutionValues(id, run, latestTemperature = null) {
    const result = run.result || {};
    const fit = run.fit || {};
    const values = [
      ["基准温度", run.baseline_c, 3, "℃"],
      ["最低温度", run.minimum_c, 3, "℃"],
      ["断电后最高温度", run.peak_c, 3, "℃"],
      ["余温 ΔT", run.overshoot_c, 3, "℃"],
      ["补偿加热电能", run.compensation_j, 2, "J"],
      [fit.ready ? "本次 K 值" : "K 估计值", result.k_j_per_k ?? fit.k_j_per_k, 1, "J/K"],
      ["余热估计", result.afterheat_j, 2, "J"],
      ["修正后溶解热", result.dissolution_j, 2, "J"],
      ["摩尔溶解焓", result.molar_kj_mol, 3, "kJ/mol"]
    ];
    if (latestTemperature !== null) values.unshift(["当前原始温度", latestTemperature, 3, "℃"]);
    $(id).replaceChildren(...values.map(([label, value, digits, unit]) => {
      const card = document.createElement("div");
      const term = document.createElement("dt");
      const description = document.createElement("dd");
      term.textContent = label;
      description.textContent = finite(value) ? `${number(value, digits)} ${unit}` : "—";
      card.append(term, description);
      return card;
    }));
  }
  function renderDissolution(status, connected) {
    const run = status.dissolution;
    const demo = status.mode === "demo";
    $("dissolution-form").hidden = Boolean(run);
    $("dissolution-start").disabled = Boolean(status.active) || state.busy || !connected || status.mode === "replay";
    $("dissolution-run").hidden = !run;
    if (!run) return;
    const phase = run.phase;
    const fit = run.fit;
    const instruction = phase === "calibrating" && fit?.ready
      ? "标定数据已足够。关掉加热棒，平台将计算修正后的溶解热。"
      : dissolutionSteps[phase];
    text("dissolution-step", instruction);
    renderDissolutionValues("dissolution-live-values", run, connected && status.latest?.temperature_valid ? status.latest.temperature_raw_c : null);
    text("dissolution-fit", fit ? `拟合 ${fit.points} 个温度点 · 升温 ${number(fit.span_c, 3)} / ${number(fit.min_span_c, 3)} ℃ · 拟合时长 ${number(fit.duration_s, 1)} 秒 · R² ${number(fit.r2, 3)}` : "");
    text("dissolution-quality", run.error || dissolutionQuality(run));
    const next = $("dissolution-next");
    const action = {baseline: ["arm_heating", "记录基准，准备加样及加热", run.baseline_ready],
      afterheat: ["confirm_peak", "确认稳定峰值", run.plateau_ready],
      peak_ready: ["arm_calibration", "溶质已完全溶解，准备标定", run.measured_power_w === 0]}[phase];
    next.hidden = !action;
    if (action) {
      next.dataset.action = action[0];
      next.textContent = action[1];
      next.disabled = !action[2] || !connected || state.busy;
    }
    const demoButton = $("dissolution-demo");
    demoButton.hidden = !demo || !["await_heating", "heating", "await_calibration", "calibrating"].includes(phase);
    demoButton.textContent = run.measured_power_w > 0 ? "模拟关掉加热" : "模拟开始加热";
    demoButton.disabled = state.busy || !connected;
    $("dissolution-save").disabled = state.busy;
  }
  function dissolutionQuality(run) {
    const result = run.result;
    if (!result) return "";
    const notes = result.quality_flags.map(flag => dissolutionWarnings[flag]);
    notes.push(`一个测温步长对应约 ${number(result.energy_per_temperature_step_j, 1)} J。`);
    return notes.join(" ");
  }
  function renderStatus() {
    const status = state.status || {};
    const frame = status.latest;
    const active = status.active;
    const isStale = stale();
    const connected = status.connection === "connected" && !isStale;
    const mode = {demo: "模拟数据", serial: "真实串口", replay: "文件回放"}[status.mode] || "等待连接";
    text("mode-badge", mode);
    $("mode-badge").classList.toggle("demo", status.mode === "demo");
    $("connection").className = `connection ${connected ? "good" : frame ? "stale" : "bad"}`;
    $("connection").querySelector("span").textContent = connected ? "数据实时更新" : status.connection === "finished" ? "回放已结束" : frame ? "数据已暂停更新" : "等待设备";
    document.body.classList.toggle("stale-values", !connected);
    text("last-update", shortDate(frame?.received_at, true));
    text("frame-meta", frame ? `第 ${frame.seq ?? "—"} 帧 · 窗口 ${number(frame.window_ms, 0)} ms${isStale ? " · 非实时值" : ""}` : "等待 ESP32 数据");
    text("value-voltage", frame?.valid === true ? number(frame.heater_voltage_v, 3) : "—");
    text("voltage-hint", `电源 ${number(frame?.source_voltage_v, 3)} V · 采样压降 ${number(frame?.shunt_voltage_v, 3)} V`);
    text("power-hint", frame?.electrical_correction_status === "wire_model_corrected" ? "已按实测电阻校正线损" : "已扣采样损耗 · 线损待校准");
    text("value-current", frame?.valid === true ? number(frame.current_a, 4) : "—");
    text("value-power", frame?.valid === true ? number(frame.power_w, 3) : "—");
    const received = Date.parse(frame?.received_at || "");
    const transit = Number.isFinite(received) ? Math.max(0, Date.now() - received) : 0;
    const temperatureFresh = connected && frame?.temperature_valid === true && (!finite(frame.temperature_age_ms) || frame.temperature_age_ms + transit <= 3000);
    text("value-temperature", temperatureFresh ? number(frame.temperature_estimate_c ?? frame.temperature_c, 3) : "—");
    text("temperature-raw", temperatureFresh ? `原始 ${number(frame.temperature_raw_c ?? frame.temperature_c, 4)} · 校准 ${number(frame.temperature_calibrated_c, 4)} °C` : "等待有效温度");
    const calibrationLabels = {uncalibrated: "待参考仪器校准", calibrated: "参考温度校准已应用", extrapolated: "超出校准温区", sensor_mismatch: "探头编号不匹配，使用原始温标"};
    text("temperature-hint", temperatureFresh ? `${calibrationLabels[frame.temperature_calibration_status] || "原始温标"} · ${frame.temperature_fit_points || 0} 点拟合` : "温度已过期或无效");
    if (!state.settingsLoaded && status.settings) {
      $("wire-resistance").value = status.settings.wire_resistance_ohms;
      $("reference-name").value = status.settings.reference_name || "";
      $("temperature-points").value = (status.settings.temperature_points || []).map(p => `${p.probe_c}, ${p.reference_c}`).join("\n");
      state.settingsLoaded = true;
    }
    const calibration = status.temperature_calibration;
    text("calibration-status", calibration ? `已保存 ${calibration.point_count} 点校准 · 拟合残差 RMS ${number(calibration.fit_rmse_c, 4)} °C · 独立测温误差待验证` : "当前使用探头原始温标，可填写与参考仪器对照的数据修正偏差。");
    text("calibration-window", temperatureFresh ? `最近 ${frame.temperature_window_count || 0} 次独立读数 · 原始均值 ${number(frame.temperature_window_mean_c, 5)} °C · 最大值与最小值之差 ${number(frame.temperature_window_range_c, 4)} °C` : "等待新鲜温度数据后显示校准用均值");
    $("save-measurement").disabled = Boolean(active) || state.busy;
    text("value-device-energy", number(frame?.energy_j, 2));
    text("value-energy", number(active?.energy_j, 2));
    text("value-duration", number(active?.integrated_time_s, 1));
    text("session-energy-hint", active ? active.name || "当前实验" : "尚未开始记录");
    text("session-time-hint", active ? `缺测 ${number(active.missing_time_s, 1)} s` : "无效区间不参与积分");
    text("record-state", active ? `正在记录：${active.name} · ${shortDate(active.started_at)} 开始` : "先观察读数，再开始记录。");
    $("start-record").disabled = state.busy || Boolean(active) || !connected;
    $("stop-record").disabled = state.busy || !active;
    $("experiment-name").disabled = Boolean(active) || state.busy;
    $("experiment-notes").disabled = Boolean(active) || state.busy;
    const notes = [];
    if (status.mode === "demo") notes.push("当前为模拟演示数据，不是实际实验测量。");
    if (status.mode === "replay") notes.push("当前为文件回放，显示保存的数据，不代表设备当前状态。");
    if (!connected) notes.push(frame ? "最后读数仅供查看，设备数据未实时更新。" : "等待有效数据源连接后即可开始记录。");
    if (status.message && (!connected || status.connection === "waiting")) notes.push(status.message);
    if (frame && frame.valid !== true) notes.push(`最近一帧无效：${(frame.quality_flags || []).join("、") || "请检查设备输出"}。该区间不作为有效电能积分。`);
    if (frame && frame.temperature_valid === false) notes.push("温度探头无效：temperature_c 为 null，请检查 DS18B20 接线；电功仍会正常记录。");
    $("notice").hidden = notes.length === 0;
    text("notice", notes.join(" "));
    text("quality-status", frame ? frame.valid === true ? "最近一帧有效" : "最近一帧无效" : "等待采样");
    $("quality-status").classList.toggle("warning", Boolean(frame) && frame.valid !== true);
    renderDissolution(status, connected);
  }
  function renderHistory() {
    const list = $("history-list");
    list.replaceChildren();
    if (!state.sessions.length) {
      const p = document.createElement("p"); p.className = "empty-list"; p.textContent = "还没有记录。开始一次实验即可保存数据。"; list.append(p); return;
    }
    state.sessions.forEach((session) => {
      const button = document.createElement("button"); button.type = "button"; button.className = `history-item${String(session.id) === String(state.selected) ? " selected" : ""}`;
      button.setAttribute("aria-pressed", String(String(session.id) === String(state.selected)));
      const title = document.createElement("strong"); title.textContent = session.name || "未命名实验";
      const info = document.createElement("div"); info.className = "history-info";
      const date = document.createElement("span"); date.textContent = shortDate(session.started_at);
      const badge = document.createElement("span"); badge.textContent = {running: "记录中", recording: "记录中", completed: "已完成", interrupted: "已中断", aborted: "已中断"}[session.status] || session.status || "已保存"; if (["running", "recording"].includes(session.status)) badge.className = "running";
      info.append(date, badge);
      const energy = document.createElement("div"); energy.className = "history-energy"; energy.textContent = `${number(session.energy_j, 2)} J · ${number(session.sample_count, 0)} 帧`;
      button.append(title, info, energy);
      button.addEventListener("click", () => selectSession(session.id, true));
      list.append(button);
    });
  }
  function renderAnalysis() {
    const detail = state.detail;
    $("analysis-empty").hidden = Boolean(detail);
    $("analysis-content").hidden = !detail;
    $("export-csv").hidden = !detail;
    $("scope-history").disabled = !detail;
    $("saved-dissolution").hidden = !detail?.dissolution;
    if (detail?.dissolution) {
      const run = detail.dissolution;
      const sample = run.sample;
      text("saved-dissolution-sample", `${sample.solute} · 加样 ${number(sample.mass_g, 3)} g · 摩尔质量 ${number(sample.molar_mass_g_mol, 3)} g/mol`);
      renderDissolutionValues("saved-dissolution-values", run);
      text("saved-dissolution-quality", run.result ? dissolutionQuality(run) : run.error || "本次记录在计算完成前结束。");
    }
    if (!detail) return;
    const {session, summary = {}} = detail;
    text("analysis-subtitle", `${session.name || "未命名实验"} · ${shortDate(session.started_at)}${session.notes ? ` · ${session.notes}` : ""}`);
    $("export-csv").href = `/api/sessions/${encodeURIComponent(session.id)}/export.csv`;
    text("summary-energy", number(summary.energy_j, 2));
    text("summary-duration", number(summary.duration_s, 1));
    text("summary-integrated", number(summary.integrated_time_s, 1));
    text("summary-missing", number(summary.missing_time_s, 1));
    text("summary-coverage", finite(summary.coverage_ratio) ? number(summary.coverage_ratio * 100, 1) : "—");
    text("summary-count", `${number(summary.valid_count, 0)} / ${number(summary.sample_count, 0)}`);
    const body = $("statistics-body"); body.replaceChildren();
    [["voltage", "加热棒电压 / V", 3], ["current", "加热棒电流 / A", 4], ["power", "加热棒功率 / W", 3], ["temperature_raw", "原始温度 / °C", 4], ["temperature_calibrated", "校准温度 / °C", 4], ["temperature", "温度拟合估计 / °C", 4]].forEach(([key, label, digits]) => {
      const row = document.createElement("tr");
      [label, ...["mean", "min", "max", "std"].map((field) => number(summary[key]?.[field], digits))].forEach((value) => { const td = document.createElement("td"); td.textContent = value; row.append(td); });
      body.append(row);
    });
  }
  async function selectSession(id, switchChart = false) {
    state.selected = id;
    const request = ++state.detailRequest;
    renderHistory();
    try {
      const detail = await api(`/api/sessions/${encodeURIComponent(id)}`);
      if (request !== state.detailRequest) return;
      state.detail = detail;
      if (switchChart) state.scope = "history";
      renderAnalysis(); renderChart();
    } catch (error) { if (request === state.detailRequest) showError(`读取记录失败：${error.message}`); }
  }
  async function refreshHistory() {
    const data = await api("/api/sessions");
    state.sessions = data.sessions || [];
    renderHistory();
    if (state.selected === null && state.sessions.length) await selectSession(state.status?.active?.id ?? state.sessions[0].id);
    else if (state.selected !== null && state.sessions.some((session) => String(session.id) === String(state.selected) && ["running", "recording"].includes(session.status))) await selectSession(state.selected);
  }
  function axisNumber(value) {
    if (!finite(value)) return "—";
    const magnitude = Math.abs(value);
    if (magnitude >= 100000 || (magnitude > 0 && magnitude < .001)) return value.toExponential(1);
    return Number(value.toPrecision(4)).toLocaleString("zh-CN", {maximumFractionDigits: 4});
  }
  function renderChart() {
    const history = state.scope === "history" && state.detail;
    const spec = {...specs[state.metric]};
    $("temperature-series-label").hidden = state.metric !== "temperature";
    if (state.metric === "temperature") {
      spec.key = state.temperatureSeries;
      spec.label = $("temperature-series").selectedOptions[0].textContent;
    }
    if (history && state.metric === "energy") { spec.key = "session_energy_j"; spec.label = "本次记录电能"; }
    const samples = history ? state.detail.samples || [] : state.live;
    const canvas = $("signal-chart");
    const width = canvas.parentElement.clientWidth;
    const height = canvas.parentElement.clientHeight;
    const pixelRatio = window.devicePixelRatio || 1;
    canvas.width = Math.max(1, Math.round(width * pixelRatio)); canvas.height = Math.max(1, Math.round(height * pixelRatio));
    const ctx = canvas.getContext("2d");
    ctx.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
    const points = samples.map((frame) => ({x: history ? frame.elapsed_s : frame.monitor_s, y: state.metric === "temperature" ? (frame[spec.key] ?? frame.temperature_c) : frame[spec.key], valid: state.metric === "temperature" ? frame.temperature_valid === true : frame.valid === true, stream: frame.stream_id, continuous: frame.interval_continuous, hostFlags: frame.host_flags || []}));
    const good = points.filter((point) => point.valid && finite(point.x) && finite(point.y));
    $("chart-empty").hidden = good.length > 0;
    $("chart-empty").querySelector("strong").textContent = samples.length ? "当前曲线暂无有效数据" : history ? "这条记录还没有采样数据" : "等待第一帧数据";
    $("chart-empty").querySelector("span:last-child").textContent = samples.length ? "无效值会保留记录，但不会连成正常曲线" : "数据到达后，曲线会自动更新";
    text("chart-title", history ? state.detail.session.name || "记录曲线" : "实时曲线");
    text("chart-unit", `${spec.label} / ${spec.unit}`);
    canvas.setAttribute("aria-label", `${history ? "选中记录" : "实时"}${spec.label}随时间变化曲线，单位${spec.unit}`);
    $("scope-live").classList.toggle("selected", !history); $("scope-history").classList.toggle("selected", Boolean(history));
    $("scope-live").setAttribute("aria-pressed", String(!history)); $("scope-history").setAttribute("aria-pressed", String(Boolean(history)));
    document.querySelectorAll("[data-metric]").forEach((button) => { button.classList.toggle("selected", button.dataset.metric === state.metric); button.setAttribute("aria-pressed", String(button.dataset.metric === state.metric)); });
    if (history) text("quality-status", `${number(state.detail.summary?.invalid_count, 0)} 帧无效 · 完整数据可导出`);
    text("chart-range", history ? `横轴：本次记录经过时间 / s${state.detail.chart_thinned ? " · 曲线抽点，统计和导出全量" : ""}` : `最近 ${samples.length} 帧 · 横轴：监测时间 / s${state.metric === "energy" ? " · 设备重启后重新累计" : ""}`);
    if (!width || !height) return;
    const pad = {left: width < 420 ? 49 : 60, right: 15, top: 14, bottom: 35};
    const plotWidth = width - pad.left - pad.right, plotHeight = height - pad.top - pad.bottom;
    let xMin = good.length ? Infinity : 0, xMax = good.length ? -Infinity : 10;
    let yMin = good.length ? Infinity : 0, yMax = good.length ? -Infinity : 1;
    good.forEach((point) => { xMin = Math.min(xMin, point.x); xMax = Math.max(xMax, point.x); yMin = Math.min(yMin, point.y); yMax = Math.max(yMax, point.y); });
    if (xMin === xMax) { xMin -= .5; xMax += .5; }
    const yPad = Math.max((yMax - yMin) * .15, (state.metric === "temperature" ? .01 : Math.abs(yMax) * .015), .0001);
    yMin -= yPad; yMax += yPad;
    const xPos = (x) => pad.left + (x - xMin) / (xMax - xMin) * plotWidth;
    const yPos = (y) => pad.top + plotHeight - (y - yMin) / (yMax - yMin) * plotHeight;
    ctx.font = "10px 'Segoe UI', 'Microsoft YaHei', sans-serif"; ctx.lineWidth = 1;
    for (let i = 0; i <= 4; i++) {
      const y = pad.top + plotHeight * i / 4;
      ctx.strokeStyle = "#eaf0f4"; ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(width - pad.right, y); ctx.stroke();
      ctx.fillStyle = "#8b9aa6"; ctx.textAlign = "right"; ctx.textBaseline = "middle"; ctx.fillText(axisNumber(yMax - (yMax - yMin) * i / 4), pad.left - 9, y);
    }
    const tickCount = width < 450 ? 3 : 5;
    for (let i = 0; i <= tickCount; i++) {
      const value = xMin + (xMax - xMin) * i / tickCount;
      ctx.fillStyle = "#8b9aa6"; ctx.textAlign = i === 0 ? "left" : i === tickCount ? "right" : "center"; ctx.textBaseline = "top";
      ctx.fillText(axisNumber(value), xPos(value), height - pad.bottom + 12);
    }
    ctx.save(); ctx.beginPath(); ctx.rect(pad.left - 3, pad.top - 3, plotWidth + 6, plotHeight + 6); ctx.clip();
    ctx.strokeStyle = spec.color; ctx.lineWidth = 2; ctx.lineJoin = "round"; ctx.lineCap = "round"; ctx.beginPath();
    let previous = null;
    points.forEach((point) => {
      if (!point.valid || !finite(point.x) || !finite(point.y)) { previous = null; return; }
      if (previous && point.continuous !== false && point.stream === previous.stream && point.x > previous.x) ctx.lineTo(xPos(point.x), yPos(point.y));
      else ctx.moveTo(xPos(point.x), yPos(point.y));
      previous = point;
    });
    ctx.stroke();
    if (good.length) { const last = good[good.length - 1]; ctx.fillStyle = spec.color; ctx.beginPath(); ctx.arc(xPos(last.x), yPos(last.y), 3, 0, Math.PI * 2); ctx.fill(); }
    ctx.restore();
  }
  async function poll() {
    try {
      const data = await api("/api/live");
      const previousActive = state.status?.active?.id;
      state.status = data.status; state.live = data.samples || [];
      showError(""); renderStatus(); renderChart();
      const activeChanged = String(previousActive) !== String(state.status?.active?.id);
      if (state.pollCount++ % 20 === 0 || activeChanged) {
        await refreshHistory();
        if (activeChanged && previousActive != null && String(previousActive) === String(state.selected)) await selectSession(state.selected);
      }
    } catch (error) {
      if (state.status) state.status = {...state.status, connection: "disconnected", message: "无法连接平台服务"};
      renderStatus();
      showError(error.name === "AbortError" ? "平台响应超时，正在等待恢复。" : `连接平台失败：${error.message}`);
    } finally { window.setTimeout(poll, 300); }
  }
  $("temperature-series").addEventListener("change", () => {
    state.temperatureSeries = $("temperature-series").value; renderChart();
  });
  $("measurement-form").addEventListener("submit", async event => {
    event.preventDefault();
    if (state.busy || state.status?.active) return;
    state.busy = true; renderStatus();
    try {
      const temperature_points = $("temperature-points").value.split(/\r?\n/).filter(line => line.trim()).map(line => {
        const parts = line.trim().split(/[,，\s]+/);
        if (parts.length !== 2 || parts.some(v => !Number.isFinite(Number(v)))) throw new Error("每行需要两个数值，依次为探头原始均值和参考温度。");
        return {probe_c: Number(parts[0]), reference_c: Number(parts[1])};
      });
      await api("/api/measurement-settings", {method: "PUT", body: JSON.stringify({
        wire_resistance_ohms: Number($("wire-resistance").value),
        reference_name: $("reference-name").value.trim(), temperature_points
      })});
      text("measurement-result", "校准已保存，将应用到后续采样和新实验。");
      state.status = await api("/api/status");
      state.settingsLoaded = false;
    } catch (error) { text("measurement-result", `保存失败，已保存参数继续生效。${error.message}`); }
    finally { state.busy = false; renderStatus(); }
  });
  $("record-form").addEventListener("submit", async (event) => {
    event.preventDefault(); if (state.busy || state.status?.active) return;
    const name = $("experiment-name").value.trim(); if (!name) { $("experiment-name").focus(); return; }
    state.busy = true; renderStatus();
    try {
      await api("/api/sessions", {method: "POST", body: JSON.stringify({name, notes: $("experiment-notes").value.trim()})});
      state.status = await api("/api/status"); state.scope = "live";
      await refreshHistory();
      if (state.status.active) await selectSession(state.status.active.id);
      showError("");
    } catch (error) { showError(`无法开始记录：${error.message}`); }
    finally { state.busy = false; renderStatus(); renderChart(); }
  });
  $("dissolution-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (state.busy || state.status?.active) return;
    state.busy = true; renderStatus();
    text("dissolution-message", "");
    try {
      const name = $("dissolution-name").value.trim();
      const solute = $("dissolution-solute").value.trim();
      if (!name || !solute) throw new Error("请填写实验名称和溶质。");
      const session = await api("/api/sessions", {method: "POST", body: JSON.stringify({
        name, dissolution: {solute, mass_g: Number($("dissolution-mass").value),
          molar_mass_g_mol: Number($("dissolution-molar-mass").value)}
      })});
      state.status = await api("/api/status");
      state.scope = "live";
      state.metric = "temperature";
      state.temperatureSeries = "temperature_raw_c";
      $("temperature-series").value = state.temperatureSeries;
      await refreshHistory(); await selectSession(session.id);
    } catch (error) { text("dissolution-message", error.message); }
    finally { state.busy = false; renderStatus(); renderChart(); }
  });
  async function advanceDissolution(action) {
    if (state.busy || !state.status?.active) return;
    state.busy = true; renderStatus();
    text("dissolution-message", "");
    try {
      await api(`/api/sessions/${state.status.active.id}/dissolution`, {method: "POST",
        body: JSON.stringify({action})});
      state.status = await api("/api/status");
    } catch (error) { text("dissolution-message", error.message); }
    finally { state.busy = false; renderStatus(); }
  }
  $("dissolution-next").addEventListener("click", () => advanceDissolution($("dissolution-next").dataset.action));
  $("dissolution-demo").addEventListener("click", () => advanceDissolution("demo_switch"));
  $("dissolution-save").addEventListener("click", () => $("stop-record").click());
  $("stop-record").addEventListener("click", async () => {
    if (state.busy || !state.status?.active) return;
    const stoppedId = state.status.active.id;
    state.busy = true; renderStatus();
    try {
      await api("/api/sessions/stop", {method: "POST", body: "{}"});
      state.status = await api("/api/status");
      await refreshHistory(); await selectSession(stoppedId, true); showError("");
    } catch (error) { showError(`无法停止记录：${error.message}`); }
    finally { state.busy = false; renderStatus(); renderChart(); }
  });
  $("scope-live").addEventListener("click", () => { state.scope = "live"; renderStatus(); renderChart(); });
  $("scope-history").addEventListener("click", () => { if (state.detail) { state.scope = "history"; renderChart(); } });
  $("chart-tabs").addEventListener("click", (event) => { const button = event.target.closest("[data-metric]"); if (button) { state.metric = button.dataset.metric; renderChart(); } });
  $("refresh-history").addEventListener("click", () => refreshHistory().catch((error) => showError(error.message)));
  window.addEventListener("resize", renderChart);
  renderStatus(); renderChart(); poll();
})();
