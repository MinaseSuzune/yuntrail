const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../launcher/ui/atelier.js'), 'utf8');
const elements = new Map();
let now = 0;
const state = {running: false, runtime: {}, progressAnimation: null};
const context = vm.createContext({
  state,
  cometT: 0,
  renderRuntime() {},
  performance: {now: () => now},
  document: {
    getElementById(id) {
      if (!elements.has(id)) {
        elements.set(id, {textContent: '', style: {}, classList: {toggle() {}}});
      }
      return elements.get(id);
    },
  },
});

for (const name of ['applyRuntime', 'sampleRunProgress', 'syncRunProgress', 'renderRunProgress', 'sampleAt']) {
  const definition = source.match(new RegExp(`  function ${name}\\([^]*?\\n  \\}`));
  assert.ok(definition, `${name} must exist in the live UI`);
  vm.runInContext(definition[0], context);
}

function snapshot(uploaded, from, elapsed = 0) {
  return {running: true, kind: 'managed', dry_run: false, job_start_cursor: 1, exit_code: null,
    progress: {uploaded_points: uploaded, point_count: 100, percent: uploaded,
      distance_km: uploaded / 50, total_distance_km: 2, route_time_s: uploaded * 10, duration_s: 1000,
      animation: {from: {uploaded_points: from, distance_km: from / 50, route_time_s: from * 10},
                  duration_s: 10, elapsed_s: elapsed, frozen: false}}};
}
function sync(value) {
  context.snapshot = value;
  vm.runInContext('applyRuntime(snapshot); renderRunProgress();', context);
}
function sample() {
  vm.runInContext('renderRunProgress()', context);
  return vm.runInContext('sampleRunProgress()', context);
}

sync(snapshot(10, 0));
assert.equal(sample().percent, 0, 'new checkpoints must not teleport the display');
let previous = 0;
for (let frame = 1; frame <= 60; frame++) {
  now = frame * 1000 / 60;
  const progress = sample().percent;
  assert.ok(progress > previous, 'every animation frame must advance');
  assert.ok(progress - previous < .02, 'per-frame progress must be continuous');
  previous = progress;
}
assert.equal(elements.get('mph-pct').textContent, '1.0%');
assert.equal(elements.get('mph-dist').textContent, '0.02 / 2.00 KM');
assert.equal(elements.get('mph-time').textContent, '00:10 / 16:40');
sync(snapshot(10, 0, 1));
now = 5000;
assert.equal(sample().percent, 5, 'polling the same checkpoint must not restart animation');
now = 10000;
const before = sample().percent;
sync(snapshot(20, 10));
assert.equal(sample().percent, before, 'batch changes must preserve visual position');
now = 15000;
assert.equal(sample().percent, 15);
assert.equal(context.cometT, 14 / 99);
now = 500000;
assert.equal(sample().percent, 20, 'server delays cannot advance beyond confirmed points');

state.progressAnimation = null;
now = 600000;
sync(snapshot(50, 40, 5));
assert.equal(sample().percent, 45, 'reload restores the middle of the server animation interval');
now += 1000;
const frozen = sample().percent;
sync({...snapshot(50, 40, 6), running: false, kind: 'idle', exit_code: 1});
now += 30000;
assert.equal(sample().percent, frozen, 'stop and failure freeze the display');
sync({...snapshot(100, 90), running: false, kind: 'idle', exit_code: 0});
now += 10000;
assert.equal(sample().percent, 100);
assert.equal(context.cometT, 1);
assert.equal(vm.runInContext('sampleAt([[0, 0], [1, 1]], 1)[0]', context), 1);
sync({...snapshot(0, 0), job_start_cursor: 2});
assert.equal(sample().percent, 0, 'a new run resets progress');
console.log('60-frame interpolation, checkpoint calibration, reload recovery, completion, and stop behavior passed.');
