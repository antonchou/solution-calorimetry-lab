// Dependency-free UI smoke test. Run with node tests/continuous_ui.cjs.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const read = file => fs.readFileSync(path.join(__dirname, "../heater_monitor/static", file), "utf8");
const html = read("index.html");
const source = read("app.js");
const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(m => m[1]);
assert.equal(ids.length, new Set(ids).size);
for (const [, id] of source.matchAll(/(?:\$|\btext)\("([^"]+)"/g)) {
  assert(ids.includes(id) || id === "dissolution-mass", id);
}
assert.match(html, /id="baseline-c"[^>]+required/);
assert.doesNotMatch(html, /id="baseline-c"[^>]+value=/);

class Element {
  constructor(tag) { this.tag = tag; }
  children = [];
  dataset = {};
  events = {};
  classList = {toggle() {}, add() {}, remove() {}};
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  get childElementCount() { return this.children.length; }
  get lastElementChild() { return this.children.at(-1); }
  querySelectorAll(tag) {
    return this.children.flatMap(c => c.tag === tag ? [c] : c.querySelectorAll(tag));
  }
  querySelector(tag) { return this.querySelectorAll(tag)[0]; }
  addEventListener(event, fn) { this.events[event] = fn; }
  setAttribute() {}
  focus() {}
}
const elements = new Map(ids.map(id => [id, new Element()]));
const get = id => elements.get(id);
const document = {
  getElementById: get, createElement: tag => new Element(tag),
  querySelectorAll: () => [], querySelector: () => new Element(), addEventListener() {}
};
// Exercise the real renderers and button listeners without a server or timers.
const script = source.replace("renderStatus(); renderChart(true); poll();",
  "globalThis.ui = {renderDissolution, renderBatches, plannedMasses, state};");
const context = {document, window: {addEventListener() {}, setInterval() {}}};
vm.runInNewContext(script, context);
const {renderDissolution, renderBatches, plannedMasses} = context.ui;
assert.equal(plannedMasses().length, 1);
get("batch-preset").events.click();
assert.deepEqual(Array.from(plannedMasses(), Number), [2.5, 1.5, 2.5, 3.5, 4]);
assert.match(get("batch-summary").textContent, /14.000/);
get("batch-add").events.click();
assert.equal(plannedMasses().length, 6);
get("batch-inputs").lastElementChild.lastElementChild.events.click();
assert.equal(plannedMasses().length, 5);
get("batch-single").events.click();
assert.equal(plannedMasses().length, 1);

const run = {phase: "await_heating", batch_masses_g: [2.5, 1.5], batches: [{batch_index: 1, mass_g: 2.5}]};
const status = {mode: "demo", active: {id: 7}, dissolution: run};
renderDissolution(status, true);
assert(get("dissolution-demo").disabled);
run.power_on_ready = true;
renderDissolution(status, true);
assert(!get("dissolution-demo").disabled);
Object.assign(run, {phase: "heating", pending_addition: 1, addition_ready: true});
renderDissolution(status, true);
assert.match(get("batch-alert").textContent, /2.500 g/);
assert(!get("confirm-addition").disabled);
assert(get("next-batch-box").hidden);
run.pending_addition = 2;
renderDissolution(status, true);
assert.match(get("batch-alert").textContent, /1.500 g/);
renderDissolution(status, false);
assert(get("batch-alert").hidden && get("confirm-addition").hidden);
Object.assign(run, {pending_addition: null, cutoff_ready: true});
renderDissolution(status, true);
assert(get("batch-alert").hidden);
Object.assign(run, {relative_temp_c: 0, measured_power_w: 6});
renderDissolution(status, true);
assert.match(get("batch-alert").textContent, /手动断电/);
assert(!get("dissolution-demo").hidden);
Object.assign(run, {phase: "calibrating", calibration_ready: true});
renderDissolution(status, true);
assert.equal(get("cal-criteria").childElementCount, 4);
assert.match(get("batch-alert").textContent, /标定条件/);
renderBatches("saved", run, 7);
assert.equal(get("saved-batch-export").href, "/api/sessions/7/batches.csv");
assert.equal(get("saved-columns").childElementCount, get("saved-rows").children[0].childElementCount);
assert.equal(get("saved-rows").children[0].lastElementChild.textContent, "—");
renderDissolution({...status, dissolution: {phase: "heating"}}, true);
assert(!get("next-batch-box").hidden);
assert(get("batch-alert").hidden);
console.log("Continuous and legacy UI smoke checks passed.");
