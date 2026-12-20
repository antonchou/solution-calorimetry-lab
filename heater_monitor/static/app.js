(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const state = {
    status: null, live: [], sessions: [], detail: null, selected: null,
    metric: "temp_power", scope: "live", busy: false, detailRequest: 0,
    pollCount: 0, settingsLoaded: false, temperatureSeries: "temperature_estimate_c",
    lastRenderedKey: "", hoverX: null, lastNotifiedPhase: ""
  };
  const specs = {
    temp_power: {key: "temperature_estimate_c", label: "温度 & 功率", unit: "°C / W", decimals: 3, color: "#b45f7a"},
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
  const text = (id, value) => { const el = $(id); if (el) el.textContent = value; };
  const stale = () => {
    const received = Date.parse(state.status?.latest?.received_at || "");
    return !Number.isFinite(received) || Date.now() - received > 3000;
  };
  let audioContext;
  function enableAudio() {
    try {
      audioContext ??= new (window.AudioContext || window.webkitAudioContext)();
      if (audioContext.state === "suspended") audioContext.resume().catch(() => {});
    } catch (_) { /* Visual alerts also work without Web Audio. */ }
  }
  document.addEventListener("click", enableAudio, {once: true});
  function beep() {
    try {
      const ctx = audioContext;
      if (ctx?.state !== "running") return;
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine"; osc.frequency.value = 660;
      gain.gain.setValueAtTime(0.08, ctx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.25);
      osc.connect(gain); gain.connect(ctx.destination);
      osc.start(); osc.stop(ctx.currentTime + 0.25);
    } catch (_) {}
  }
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
    addition_overshoot: "加样延迟，温度已超出允许范围。",
    cutoff_delay_excessive: "末份回温后断电延迟过大。",
    return_not_recorded: "未记录到回温时刻。",
    initial_temperature_mismatch: "实测起温与手填基准不符。",
    cutoff_away_from_baseline: "断电时的温度偏离基准，请注意核对。",
    dissolution_drop_unresolved: "没有记录到清楚的溶解降温。",
    afterheat_unresolved: "未测到高于基准的余温，余热和修正值待测。",
    afterheat_near_resolution: "余温不到两个测温步长，结果仅供参考。",
    nonpositive_corrected_heat: "余热修正大于或等于补偿电能，请核对实验数据。",
    temperature_gap_during_compensation: "补偿加热期间温度严重缺测，未自动输出定量结果。",
    isolated_peak_spike: "余温阶段出现孤立尖峰，已保留原始读数，余热和修正结果留空。"
  };
  const dissolutionSteps = {
    baseline: "步骤 1：保持加热关闭，等待溶液温度稳定后锁定基准温度。",
    await_heating: "步骤 2：基准已锁定！请投入第 1 份样品并开启加热电源进行电补偿。",
    heating: "步骤 2：补偿加热中。等温度回升至基准虚线时，可断电测余温（或点击下方按钮连续投入下一份）。",
    afterheat: "步骤 3：已检测到断电！保持搅拌，等待加热丝余热完全释放至最高温度不再升高。",
    peak_ready: "步骤 4：余温峰值已锁定！确认溶质完全溶解后，点击准备环境 K 值标定。",
    await_calibration: "步骤 4：请开启额定功率加热，用本轮同一杯溶液标定 K。",
    calibrating: "步骤 4：正在对溶液稳定加热（累计电功 Q_cal），达到目标温升后请关掉加热电源。",
    calibrating_afterheat: "步骤 4：标定已断电！等待余热全部释放至温度不再升高，系统将自动结算环境 K 值。",
    complete: "步骤 5：已按本轮 K 值扣除估算余热，请核对结果并保存记录。",
    failed: "本次实验数据中断或异常，可以结束并保存记录。"
  };
  const continuous = run => Boolean(run.batch_masses_g?.length);
  const plannedMasses = () => Array.from($("batch-inputs").querySelectorAll("input"), input => input.value);
  function updateMassSummary() {
    const masses = plannedMasses().map(Number);
    const total = masses.every(m => m >= 0.001 && m <= 10000)
      ? `累计 ${number(masses.reduce((a, b) => a + b, 0), 3)} g` : "请补全质量";
    text("batch-summary", `加样计划 · ${masses.length} 份 · ${total}`);
    $("batch-add").disabled = masses.length >= 100;
  }
  function editPlan(masses) {
    $("batch-inputs").replaceChildren(...masses.map((mass, i) => {
      const row = document.createElement("div");
      const label = document.createElement("label");
      label.textContent = `第 ${i + 1} 份（g）`;
      const input = document.createElement("input");
      Object.assign(input, {type: "number", min: "0.001", max: "10000", step: "any", required: true, value: mass});
      if (!i) input.id = "dissolution-mass";
      label.append(input);
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "icon-button";
      remove.textContent = "×";
      remove.setAttribute("aria-label", `删除第 ${i + 1} 份`);
      remove.disabled = masses.length === 1;
      remove.addEventListener("click", () => editPlan(plannedMasses().filter((_, index) => index !== i)));
      row.append(label, remove);
      return row;
    }));
    updateMassSummary();
  }
  $("batch-inputs").addEventListener("input", updateMassSummary);
  $("batch-add").addEventListener("click", () => {
    editPlan([...plannedMasses(), ""]);
    $("batch-inputs").lastElementChild.querySelector("input").focus();
  });
  $("batch-preset").addEventListener("click", () => editPlan([2.5, 1.5, 2.5, 3.5, 4.0]));
  $("batch-single").addEventListener("click", () => editPlan([plannedMasses()[0]]));
  editPlan([2.5]);

  const batchColumns = [
    ["批次", "batch_index", 0], ["溶质", "solute"], ["单批 / g", "mass_g", 3],
    ["累计 / g", "cum_mass_g", 3], ["投料确认时刻 / s", "added_at_s"], ["回温累计 / s", "return_time_s"],
    ["累计电功 / J", "cum_compensation_j"], ["单批时长 / s", "duration_s"], ["单批电功 / J", "compensation_j"],
    ["最低温 / ℃", "minimum_c", 3], ["确认延迟 / s", "addition_delay_s"], ["延迟电功 / J", "addition_delay_j"],
    ["余热扣除 / J", "afterheat_j"], ["单批净热 / J", "dissolution_j"], ["累计净热 / J", "cum_dissolution_j"],
    ["单批摩尔溶解焓 / (kJ/mol)", "molar_kj_mol", 3], ["累计积分溶解焓 / (kJ/mol)", "cum_molar_kj_mol", 3]
  ];
  function renderBatches(prefix, run, id) {
    const raw = run.batches || [];
    const results = run.result?.batches || [];
    const rows = raw.length > results.length ? raw : results;
    $(`${prefix}-batches`).hidden = !rows.length;
    if (!rows.length) return;
    const link = $(`${prefix}-batch-export`);
    link.hidden = !continuous(run);
    link.href = `/api/sessions/${encodeURIComponent(id)}/batches.csv`;
    const head = $(`${prefix}-columns`);
    if (!head.childElementCount) head.replaceChildren(...batchColumns.map(([title]) => {
      const th = document.createElement("th");
      th.scope = "col";
      th.textContent = title;
      return th;
    }));
    $(`${prefix}-rows`).replaceChildren(...rows.map((_, i) => {
      const batch = {...raw[i], ...results[i]};
      const tr = document.createElement("tr");
      for (const [, key, digits] of batchColumns) {
        const td = document.createElement("td");
        td.textContent = key === "solute" ? batch.solute ?? run.sample?.solute ?? "—" : number(batch[key], digits);
        tr.append(td);
      }
      return tr;
    }));
  }
  function renderCalibration(run, connected) {
    const box = $("cal-progress");
    box.hidden = !continuous(run) || !["await_calibration", "calibrating", "calibrating_afterheat"].includes(run.phase) || !connected;
    if (box.hidden) return;
    const criteria = [
      ["通电", run.calibration_duration_s, 20, 1, "s"],
      ["功率采样", run.cal_power_samples, 6, 0, "点"],
      ["温度采样", run.cal_temp_samples, 6, 0, "点"],
      ["温升", run.cal_rise_c, run.cal_target_rise_c, 3, "℃"]
    ];
    $("cal-criteria").replaceChildren(...criteria.map(([name, value, target, digits, unit]) => {
      const item = document.createElement("span");
      const ready = finite(value) && finite(target) && value >= target;
      item.classList.toggle("met", ready);
      item.textContent = `${ready ? "✓ " : ""}${name} ${number(value, digits)} / ${number(target, digits)} ${unit}`;
      return item;
    }));
    text("cal-details", `标定起温 ${number(run.cal_base_temp_c, 3)} ℃ · 电功 ${number(run.calibration_j)} J · 最低温升 ${number(run.cal_min_rise_c, 3)} ℃ · 近期 K 相对极差 ${number(run.cal_k_spread_pct)}% · 拟合参考 ${number(run.fit?.k_j_per_k, 1)} J/K（待余热释放后结算）`);
  }
  function renderContinuous(run, connected, sessionId) {
    const {phase, pending_addition: pending} = run;
    const confirm = $("confirm-addition");
    const alert = $("batch-alert");
    confirm.hidden = alert.hidden = true;
    renderCalibration(run, connected);
    renderBatches("live", run, sessionId);
    if (!continuous(run)) return dissolutionSteps[phase];
    if (!connected) return "实时数据已暂停，操作提示已停用。请核对现场电源和液温。";
    const count = run.batch_masses_g.length;
    let step = dissolutionSteps[phase];
    let reminder = "";
    if (phase === "await_heating") {
      step = run.power_on_ready ? "请开启加热电源，检测到通电后再投第 1 份。" : "保持断电，等待新的有效液温读数。";
    } else if (phase === "heating") {
      step = `第 ${run.current_batch?.batch_index ?? 1} / ${count} 份 · 保持搅拌，等待回温。`;
      if (pending) {
        const sample = `第 ${pending} / ${count} 份 · ${number(run.batch_masses_g[pending - 1], 3)} g`;
        step = "保持通电。投入后立即确认，确认操作不会重置计时。";
        confirm.hidden = false;
        confirm.disabled = state.busy || !run.addition_ready || Boolean(run.error);
        confirm.textContent = `已投入${sample}`;
        if (run.addition_ready) reminder = `请投入${sample}`;
      } else if (run.cutoff_ready && finite(run.relative_temp_c) && run.measured_power_w > 0) {
        reminder = "末份已回到基准，请立即手动断电";
        step = "断电后继续搅拌，等待测定余温峰值。";
      }
    } else if (phase === "calibrating") {
      step = "保持稳定加热，等待四项标定条件全部满足。";
      if (run.calibration_ready) {
        reminder = "标定条件已满足，请手动断电";
        step = "断电后等待标定余热释放。";
      }
    }
    if (reminder && !run.error) {
      alert.hidden = false;
      if (alert.textContent !== reminder) alert.textContent = reminder;
      const key = `${sessionId}:${phase}:${pending ?? "off"}`;
      if (key !== state.lastNotifiedPhase) {
        state.lastNotifiedPhase = key;
        beep();
      }
    }
    return run.error || run.notice || step;
  }
  function updateStepper(phase) {
    document.querySelector("#dissolution-stepper li").textContent = phase === "baseline" ? "1. 稳基准" : "1. 填写基准";
    const mapPhase = {
      baseline: 0, await_heating: 1, heating: 1,
      afterheat: 2, peak_ready: 2,
      await_calibration: 3, calibrating: 3, calibrating_afterheat: 3,
      complete: 4, failed: 4
    };
    const idx = mapPhase[phase] ?? 0;
    document.querySelectorAll("#dissolution-stepper li").forEach((li, i) => {
      li.classList.toggle("done", i < idx);
      li.classList.toggle("active", i === idx);
    });
  }
  function renderDissolutionValues(id, run, latestTemperature = null) {
    const result = run.result || {};
    const kVal = result.k_j_per_k ?? ("cal_live_k_j_per_k" in run ? run.cal_live_k_j_per_k : run.fit?.k_j_per_k);
    const values = [
      ["基准温度 T_base", run.baseline_c, 3, "℃"],
      ["最低温度 T_min", run.minimum_c, 3, "℃"],
      ["断电最高余温 T_peak", run.peak_c, 3, "℃"],
      ["余温温升 ΔT_max", run.overshoot_c, 3, "℃"],
      [continuous(run) ? (result.compensation_j != null ? "回温累计电功" : "累计补偿电功") : result.compensation_j != null ? "总补偿电功" : "当前批补偿电功", result.compensation_j ?? run.compensation_j, 2, "J"],
      [result.k_j_per_k ? "本轮环境 K 值" : "实时 K 估计", kVal, 1, "J/K"],
      ["余热扣除 Q_w", result.afterheat_j, 2, "J"],
      ["当量时间 t_w", result.equivalent_time_tw_s, 1, "s"],
      ["净溶解热 Q_true", result.dissolution_j, 2, "J"],
      ["摩尔溶解焓 ΔH", result.molar_kj_mol, 3, "kJ/mol"]
    ];
    if (continuous(run)) {
      values.splice(1, 0, ["相对基准 ΔT", run.relative_temp_c, 3, "℃"], ["实测起温", run.initial_temperature_c, 3, "℃"],
        ["累计补偿时长", run.compensation_duration_s, 2, "s"]);
      if (run.cutoff_delay_s != null || run.result) values.push(
        ["断电延迟", run.cutoff_delay_s, 2, "s"], ["延迟电功", run.cutoff_delay_j, 2, "J"],
        ["实际总通电能", result.total_input_j ?? run.compensation_j, 2, "J"]);
    }
    if (latestTemperature !== null) values.unshift(["当前溶液温度", latestTemperature, 3, "℃"]);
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
    if (!run) { state.lastNotifiedPhase = ""; return; }
    const phase = run.phase;
    updateStepper(phase);
    const withheld = phase === "complete" && run.result?.dissolution_j == null;
    let instruction = renderContinuous(run, connected, status.active?.id) || "";
    if (!continuous(run) && phase === "calibrating" && run.error) {
      instruction = "步骤 4：本段标定无效，请关闭加热电源。";
    } else if (withheld && connected && !run.error && !run.notice) {
      instruction = "步骤 5：本轮数据未通过质量检查，未给出总净溶解热和摩尔溶解焓。可保存记录并查看原因。";
    }
    text("dissolution-step", instruction);
    const curTemp = connected && (!continuous(run) || finite(run.relative_temp_c)) && status.latest?.temperature_valid
      ? (status.latest.temperature_calibrated_c ?? status.latest.temperature_raw_c) : null;
    renderDissolutionValues("dissolution-live-values", connected ? run : {...run, relative_temp_c: null, cal_live_k_j_per_k: null}, curTemp);
    $("next-batch-box").hidden = continuous(run) || phase !== "heating";
    if (!continuous(run) && phase === "heating") {
      text("cur-batch-num", String((run.batches || []).length));
      $("dissolution-next-batch").disabled = !run.next_batch_ready || state.busy || !connected;
    }
    const calTotalJ = run.result?.cal_total_j ?? run.cal_total_j;
    const calTotalDt = run.result?.cal_total_dt_c ?? run.cal_total_dt_c;
    const calInfo = calTotalJ
      ? `标定累计电能 ${number(calTotalJ, 2)} J · 平衡总温升 ${number(calTotalDt, 3)} ℃`
      : (run.fit && ["calibrating", "calibrating_afterheat"].includes(phase) ? `动态拟合 ${run.fit.points} 点 · 升温 ${number(run.fit.span_c, 3)} ℃ · R² ${number(run.fit.r2, 3)}` : "");
    text("dissolution-fit", continuous(run) && !calTotalJ ? "" : calInfo);
    text("dissolution-quality", run.error || dissolutionQuality(run));
    const next = $("dissolution-next");
    const actionMap = {
      baseline: ["arm_heating", "锁定基准温度，准备加样", run.baseline_ready],
      afterheat: ["confirm_peak", "确认余温已达最高点", run.plateau_ready],
      peak_ready: ["arm_calibration", "溶质已全溶，准备本轮环境 K 标定", run.measured_power_w === 0],
      calibrating_afterheat: ["confirm_cal_peak", "确认标定余热结束并结算 K", run.cal_plateau_ready]
    };
    const action = actionMap[phase];
    next.hidden = !action;
    next.classList.remove("pulse");
    if (action) {
      next.dataset.action = action[0];
      next.textContent = action[1];
      next.disabled = !action[2] || !connected || state.busy;
      if (action[2] && connected && !run.error) {
        next.classList.add("pulse");
        if (state.lastNotifiedPhase !== `${phase}_ready`) {
          state.lastNotifiedPhase = `${phase}_ready`;
          beep();
        }
      }
    }
    const demoButton = $("dissolution-demo");
    demoButton.hidden = !demo || !["await_heating", "heating", "await_calibration", "calibrating"].includes(phase);
    demoButton.textContent = run.measured_power_w > 0 ? "模拟关掉加热电源" : "模拟开启加热电源";
    demoButton.disabled = state.busy || !connected || (continuous(run) && phase === "await_heating" && !run.power_on_ready && !(run.measured_power_w > 0));
    $("dissolution-save").disabled = state.busy;
  }
  function dissolutionQuality(run) {
    const result = run.result;
    if (!result) return "";
    const notes = (result.quality_flags || []).map(flag => dissolutionWarnings[flag]).filter(Boolean);
    const volNote = run.solvent_volume_ml ? `当前容积 ${run.solvent_volume_ml} mL 下，` : "";
    notes.push(`${volNote}每 1 格测温步长对应 ${number(result.energy_per_temperature_step_j, 1)} J。`);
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
    text("calibration-status", calibration ? `温度已 ${calibration.point_count} 点校准 (RMS ${number(calibration.fit_rmse_c, 4)} °C)` : "温度使用探头原始温标 · 每次实验现场测算环境 K 值");
    text("calibration-window", temperatureFresh ? `最近 ${frame.temperature_window_count || 0} 次独立读数 · 原始均值 ${number(frame.temperature_window_mean_c, 5)} °C · 极差 ${number(frame.temperature_window_range_c, 4)} °C` : "等待新鲜温度数据后显示校准用均值");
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
      const volText = run.solvent_volume_ml ? `溶剂 ${run.solvent_volume_ml} mL` : "溶剂容积未记录";
      const batchText = Array.isArray(run.batches) && run.batches.length ? `共 ${run.batches.length} 批记录` : `单次加样 ${number(sample.mass_g, 3)} g`;
      text("saved-dissolution-sample", `${sample.solute} · ${volText} · ${batchText} · 摩尔质量 ${number(sample.molar_mass_g_mol, 3)} g/mol`);
      renderDissolutionValues("saved-dissolution-values", run);
      renderBatches("saved", run, detail.session.id);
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
      state.lastRenderedKey = "";
      renderAnalysis(); renderChart(true);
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
  function renderChart(force = false) {
    const history = state.scope === "history" && state.detail;
    const samples = history ? state.detail.samples || [] : state.live;
    const lastSeq = samples.length ? samples[samples.length - 1].seq : -1;
    const renderKey = `${history ? "H" + state.detail?.session?.id : "L"}_${state.metric}_${state.temperatureSeries}_${samples.length}_${lastSeq}_${state.hoverX}`;
    if (!force && renderKey === state.lastRenderedKey) return;
    state.lastRenderedKey = renderKey;

    const isCombo = state.metric === "temp_power";
    const isTempMetric = state.metric === "temperature" || isCombo;
    const spec = {...specs[state.metric]};
    $("temperature-series-label").hidden = !isTempMetric;
    if (isTempMetric) {
      spec.key = state.temperatureSeries;
      if (!isCombo) spec.label = $("temperature-series").selectedOptions[0].textContent;
    }
    if (history && state.metric === "energy") { spec.key = "session_energy_j"; spec.label = "本次记录电能"; }

    const canvas = $("signal-chart");
    const width = canvas.parentElement.clientWidth;
    const height = canvas.parentElement.clientHeight;
    const pixelRatio = window.devicePixelRatio || 1;
    canvas.width = Math.max(1, Math.round(width * pixelRatio));
    canvas.height = Math.max(1, Math.round(height * pixelRatio));
    const ctx = canvas.getContext("2d");
    ctx.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);

    const points = samples.map((frame) => ({
      x: history ? frame.elapsed_s : frame.monitor_s,
      y: isTempMetric ? (frame[spec.key] ?? frame.temperature_c) : frame[spec.key],
      p: frame.power_w,
      i: frame.current_a,
      valid: isTempMetric ? frame.temperature_valid === true : frame.valid === true,
      pValid: frame.valid === true && finite(frame.power_w),
      stream: frame.stream_id,
      continuous: frame.interval_continuous,
      flags: frame.quality_flags || []
    }));
    const good = points.filter((pt) => pt.valid && finite(pt.x) && finite(pt.y));

    $("chart-empty").hidden = good.length > 0;
    $("chart-empty").querySelector("strong").textContent = samples.length ? "当前曲线暂无有效数据" : history ? "这条记录还没有采样数据" : "等待第一帧数据";
    text("chart-title", history ? state.detail.session.name || "记录曲线" : "实时曲线");
    text("chart-unit", `${spec.label} / ${spec.unit}`);
    $("scope-live").classList.toggle("selected", !history); $("scope-history").classList.toggle("selected", Boolean(history));
    document.querySelectorAll("[data-metric]").forEach((button) => { button.classList.toggle("selected", button.dataset.metric === state.metric); button.setAttribute("aria-pressed", String(button.dataset.metric === state.metric)); });
    if (history) text("quality-status", `${number(state.detail.summary?.invalid_count, 0)} 帧无效 · 完整数据可导出`);
    text("chart-range", history ? `横轴：本次记录经过时间 / s${state.detail.chart_thinned ? " · 曲线抽点，统计和导出全量" : ""}` : `最近 ${samples.length} 帧 · 鼠标悬停可查看精确读数`);
    if (!width || !height) return;

    const pad = {left: 60, right: isCombo ? 54 : 18, top: 18, bottom: 35};
    const plotWidth = width - pad.left - pad.right, plotHeight = height - pad.top - pad.bottom;
    let xMin = good.length ? Infinity : 0, xMax = good.length ? -Infinity : 10;
    let yMin = good.length ? Infinity : 0, yMax = good.length ? -Infinity : 1;
    let pMax = 1.0;
    good.forEach((pt) => { xMin = Math.min(xMin, pt.x); xMax = Math.max(xMax, pt.x); yMin = Math.min(yMin, pt.y); yMax = Math.max(yMax, pt.y); });
    if (isCombo) {
      points.forEach((pt) => { if (pt.pValid && pt.p > pMax) pMax = pt.p; });
      pMax *= 1.15;
    }
    const run = history ? state.detail?.dissolution : state.status?.dissolution;
    if (isTempMetric && run && finite(run.baseline_c)) {
      yMin = Math.min(yMin, run.baseline_c);
      yMax = Math.max(yMax, run.baseline_c);
    }
    if (xMin === xMax) { xMin -= .5; xMax += .5; }
    const yPad = Math.max((yMax - yMin) * .16, (isTempMetric ? .015 : Math.abs(yMax) * .015), .0001);
    yMin -= yPad; yMax += yPad;
    const xPos = (x) => pad.left + (x - xMin) / (xMax - xMin) * plotWidth;
    const yPos = (y) => pad.top + plotHeight - (y - yMin) / (yMax - yMin) * plotHeight;
    const pPos = (p) => pad.top + plotHeight - Math.max(0, p) / pMax * plotHeight;

    ctx.font = "10px 'Segoe UI', 'Microsoft YaHei', sans-serif"; ctx.lineWidth = 1;
    for (let i = 0; i <= 4; i++) {
      const y = pad.top + plotHeight * i / 4;
      ctx.strokeStyle = "#eaf0f4"; ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(width - pad.right, y); ctx.stroke();
      ctx.fillStyle = "#8b9aa6"; ctx.textAlign = "right"; ctx.textBaseline = "middle";
      ctx.fillText(axisNumber(yMax - (yMax - yMin) * i / 4), pad.left - 8, y);
      if (isCombo) {
        ctx.fillStyle = "#dc7c3d"; ctx.textAlign = "left";
        ctx.fillText(axisNumber(pMax * (1 - i / 4)) + "W", width - pad.right + 6, y);
      }
    }
    const tickCount = width < 450 ? 3 : 5;
    for (let i = 0; i <= tickCount; i++) {
      const value = xMin + (xMax - xMin) * i / tickCount;
      ctx.fillStyle = "#8b9aa6"; ctx.textAlign = i === 0 ? "left" : i === tickCount ? "right" : "center"; ctx.textBaseline = "top";
      ctx.fillText(axisNumber(value) + "s", xPos(value), height - pad.bottom + 12);
    }

    ctx.save(); ctx.beginPath(); ctx.rect(pad.left - 2, pad.top - 2, plotWidth + 4, plotHeight + 4); ctx.clip();

    // Draw baseline horizontal reference line in dissolution mode
    if (isTempMetric && run && finite(run.baseline_c)) {
      const by = yPos(run.baseline_c);
      ctx.save();
      ctx.strokeStyle = "#23765c"; ctx.setLineDash([5, 4]); ctx.lineWidth = 1.2;
      ctx.beginPath(); ctx.moveTo(pad.left, by); ctx.lineTo(width - pad.right, by); ctx.stroke();
      ctx.fillStyle = "#23765c"; ctx.textAlign = "left"; ctx.textBaseline = "bottom";
      ctx.fillText(`基准 ${number(run.baseline_c, 3)}℃`, pad.left + 6, by - 3);
      ctx.restore();
    }

    // Draw event vertical markers (heat_on, heat_off, peak, cal_on, cal_off, cal_peak)
    if (run && Array.isArray(run.events) && samples.length) {
      const activeId = state.status?.active?.id;
      const sessionFrame = history ? null : samples.find((f) => f.session_id === activeId && finite(f.elapsed_s));
      const offset = history ? 0 : (sessionFrame ? sessionFrame.monitor_s - sessionFrame.elapsed_s : 0);
      run.events.forEach((ev) => {
        const ex = ev.elapsed_s + offset;
        if (ex >= xMin && ex <= xMax) {
          const px = xPos(ex);
          ctx.save();
          ctx.strokeStyle = ev.kind.includes("peak") ? "#b43e3e90" : "#376b9270";
          ctx.setLineDash([3, 3]); ctx.lineWidth = 1;
          ctx.beginPath(); ctx.moveTo(px, pad.top); ctx.lineTo(px, pad.top + plotHeight); ctx.stroke();
          ctx.fillStyle = ev.kind.includes("peak") ? "#b43e3e" : "#376b92";
          ctx.textAlign = "left"; ctx.textBaseline = "top";
          ctx.fillText(ev.label, px + 3, pad.top + 3);
          ctx.restore();
        }
      });
    }

    // Draw segmented power shaded area in combo mode (break on invalid/gap/stream switch)
    if (isCombo) {
      ctx.fillStyle = "#dc7c3d22";
      const baseY = pad.top + plotHeight;
      let segStart = false;
      let prevP = null;
      const closeSegment = () => {
        if (segStart && prevP) {
          ctx.lineTo(xPos(prevP.x), baseY);
          ctx.closePath();
          ctx.fill();
        }
        segStart = false;
        prevP = null;
      };
      points.forEach((pt) => {
        if (!pt.pValid || !finite(pt.x)) {
          closeSegment();
          return;
        }
        const continuous = prevP && pt.continuous !== false && pt.stream === prevP.stream && pt.x > prevP.x;
        if (!continuous) {
          closeSegment();
          ctx.beginPath();
          ctx.moveTo(xPos(pt.x), baseY);
          ctx.lineTo(xPos(pt.x), pPos(pt.p));
          segStart = true;
        } else {
          ctx.lineTo(xPos(pt.x), pPos(pt.p));
        }
        prevP = pt;
      });
      closeSegment();
    }

    // Main line
    ctx.strokeStyle = spec.color; ctx.lineWidth = 2; ctx.lineJoin = "round"; ctx.lineCap = "round"; ctx.beginPath();
    let previous = null;
    points.forEach((point) => {
      if (!point.valid || !finite(point.x) || !finite(point.y)) { previous = null; return; }
      if (previous && point.continuous !== false && point.stream === previous.stream && point.x > previous.x) ctx.lineTo(xPos(point.x), yPos(point.y));
      else ctx.moveTo(xPos(point.x), yPos(point.y));
      previous = point;
    });
    ctx.stroke();

    if (good.length) {
      const last = good[good.length - 1];
      ctx.fillStyle = spec.color; ctx.beginPath(); ctx.arc(xPos(last.x), yPos(last.y), 3, 0, Math.PI * 2); ctx.fill();
    }

    // Crosshair hover tooltip
    const tooltip = $("chart-tooltip");
    if (state.hoverX !== null && good.length) {
      const targetT = xMin + ((state.hoverX - pad.left) / plotWidth) * (xMax - xMin);
      let nearest = good[0], bestDist = Math.abs(good[0].x - targetT);
      for (let i = 1; i < good.length; i++) {
        const d = Math.abs(good[i].x - targetT);
        if (d < bestDist) { bestDist = d; nearest = good[i]; }
      }
      const cx = xPos(nearest.x), cy = yPos(nearest.y);
      ctx.strokeStyle = "#122d4655"; ctx.setLineDash([2, 2]); ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(cx, pad.top); ctx.lineTo(cx, pad.top + plotHeight); ctx.stroke();
      ctx.fillStyle = "#fff"; ctx.strokeStyle = spec.color; ctx.setLineDash([]); ctx.lineWidth = 2;
      ctx.beginPath(); ctx.arc(cx, cy, 4, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
      tooltip.hidden = false;
      tooltip.innerHTML = `时间: ${number(nearest.x, 1)} s<br>${isTempMetric ? "温度" : spec.label}: ${number(nearest.y, spec.decimals)} ${isTempMetric ? "°C" : spec.unit}${finite(nearest.p) ? `<br>功率: ${number(nearest.p, 3)} W · 电流: ${number(nearest.i, 3)} A` : ""}`;
    } else {
      tooltip.hidden = true;
    }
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

  // Mode Tabs
  $("tab-dissolution").addEventListener("click", () => {
    $("tab-dissolution").setAttribute("aria-selected", "true");
    $("tab-regular").setAttribute("aria-selected", "false");
    $("tab-dissolution").classList.add("selected"); $("tab-regular").classList.remove("selected");
    $("pane-dissolution").hidden = false; $("pane-regular").hidden = true;
  });
  $("tab-regular").addEventListener("click", () => {
    $("tab-dissolution").setAttribute("aria-selected", "false");
    $("tab-regular").setAttribute("aria-selected", "true");
    $("tab-regular").classList.add("selected"); $("tab-dissolution").classList.remove("selected");
    $("pane-regular").hidden = false; $("pane-dissolution").hidden = true;
  });

  // Solute preset autofill
  $("solute-preset").addEventListener("change", () => {
    const val = $("solute-preset").value;
    if (val === "custom") { $("dissolution-solute").value = ""; $("dissolution-solute").focus(); return; }
    const [name, mm] = val.split("|");
    $("dissolution-solute").value = name;
    $("dissolution-molar-mass").value = mm;
    $("dissolution-name").value = `${name}溶解热测定`;
  });

  // Canvas hover events
  const canvasEl = $("signal-chart");
  canvasEl.addEventListener("mousemove", (e) => {
    const rect = canvasEl.getBoundingClientRect();
    state.hoverX = e.clientX - rect.left;
    renderChart(true);
  });
  canvasEl.addEventListener("mouseleave", () => { state.hoverX = null; renderChart(true); });

  $("temperature-series").addEventListener("change", () => { state.temperatureSeries = $("temperature-series").value; renderChart(true); });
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
        reference_name: $("reference-name").value.trim(),
        temperature_points
      })});
      text("measurement-result", "校准参数已保存，将应用到后续采样和新实验。");
      state.status = await api("/api/status");
      state.settingsLoaded = false;
    } catch (error) { text("measurement-result", `保存失败：${error.message}`); }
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
    finally { state.busy = false; renderStatus(); renderChart(true); }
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
      const volRaw = $("dissolution-volume").value.trim();
      const volumeMl = volRaw ? Number(volRaw) : null;
      const session = await api("/api/sessions", {method: "POST", body: JSON.stringify({
        name, dissolution: {
          solute,
          mass_g: Number($("dissolution-mass").value),
          baseline_c: Number($("baseline-c").value),
          batch_masses_g: plannedMasses().map(Number),
          cal_target_rise_c: $("cal-target").value ? Number($("cal-target").value) : null,
          molar_mass_g_mol: Number($("dissolution-molar-mass").value),
          solvent_volume_ml: volumeMl
        }
      })});
      $("baseline-c").value = "";
      state.status = await api("/api/status");
      state.scope = "live";
      state.metric = "temp_power";
      await refreshHistory(); await selectSession(session.id);
    } catch (error) { text("dissolution-message", error.message); }
    finally { state.busy = false; renderStatus(); renderChart(true); }
  });

  async function advanceDissolution(action, extra = {}) {
    if (state.busy || !state.status?.active) return;
    state.busy = true; renderStatus();
    text("dissolution-message", "");
    try {
      await api(`/api/sessions/${state.status.active.id}/dissolution`, {method: "POST",
        body: JSON.stringify({action, ...extra})});
      state.status = await api("/api/status");
      renderChart(true);
    } catch (error) { text("dissolution-message", error.message); }
    finally { state.busy = false; renderStatus(); }
  }
  $("confirm-addition").addEventListener("click", () => {
    const run = state.status?.dissolution;
    if (run?.addition_ready && run.pending_addition && !stale() && state.status.connection === "connected") {
      advanceDissolution("confirm_addition", {expected_batch: run.pending_addition});
    }
  });
  $("dissolution-next").addEventListener("click", () => advanceDissolution($("dissolution-next").dataset.action));
  $("dissolution-next-batch").addEventListener("click", () => {
    const m = Number($("next-batch-mass").value);
    if (!Number.isFinite(m) || m <= 0) { text("dissolution-message", "请输入有效的下一份样品质量（g）。"); return; }
    const expectedBatch = (state.status?.dissolution?.batches || []).length || 1;
    advanceDissolution("next_batch", {mass_g: m, expected_batch: expectedBatch});
  });
  $("dissolution-demo").addEventListener("click", event => {
    if (event.detail > 1 || stale() || state.status?.connection !== "connected") return;
    advanceDissolution("demo_switch");
  });
  $("dissolution-save").addEventListener("click", () => {
    const phase = state.status?.dissolution?.phase;
    if (phase && !["complete", "failed"].includes(phase)) {
      if (!window.confirm("当前溶解热实验尚未完成最终结算，确定要提前结束并保存吗？")) return;
    }
    $("stop-record").click();
  });
  $("stop-record").addEventListener("click", async () => {
    if (state.busy || !state.status?.active) return;
    const stoppedId = state.status.active.id;
    state.busy = true; renderStatus();
    try {
      await api("/api/sessions/stop", {method: "POST", body: "{}"});
      state.status = await api("/api/status");
      state.settingsLoaded = false;
      await refreshHistory(); await selectSession(stoppedId, true); showError("");
    } catch (error) { showError(`无法停止记录：${error.message}`); }
    finally { state.busy = false; renderStatus(); renderChart(true); }
  });
  $("scope-live").addEventListener("click", () => { state.scope = "live"; renderStatus(); renderChart(true); });
  $("scope-history").addEventListener("click", () => { if (state.detail) { state.scope = "history"; renderChart(true); } });
  $("chart-tabs").addEventListener("click", (event) => { const button = event.target.closest("[data-metric]"); if (button) { state.metric = button.dataset.metric; renderChart(true); } });
  $("refresh-history").addEventListener("click", () => refreshHistory().catch((error) => showError(error.message)));
  window.addEventListener("resize", () => renderChart(true));
  window.setInterval(() => {
    if (state.status?.connection === "connected" && stale() && !document.body.classList.contains("stale-values")) renderStatus();
  }, 500);
  renderStatus(); renderChart(true); poll();
})();
