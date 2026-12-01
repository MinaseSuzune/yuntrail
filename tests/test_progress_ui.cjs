const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../launcher/ui/atelier.js'), 'utf8');
const elements = new Map();
const state = {running: false, runtime: {}};
const context = vm.createContext({
  state,
  cometT: 0,
  renderRuntime() {},
  document: {
    getElementById(id) {
      if (!elements.has(id)) {
        elements.set(id, {textContent: '', style: {}, classList: {toggle() {}}});
      }
      return elements.get(id);
    },
  },
});

for (const name of ['applyRuntime', 'renderRunProgress']) {
  const definition = source.match(new RegExp(`  function ${name}\\([^]*?\\n  \\}`));
  assert.ok(definition, `${name} must exist in the live UI`);
  vm.runInContext(definition[0], context);
}

const progress = {uploaded_points: 50, point_count: 291, percent: 17.2,
                  distance_km: .36, total_distance_km: 2.16, route_time_s: 98, duration_s: 544};
context.snapshot = {running: true, kind: 'managed', dry_run: false, elapsed_s: 5000, progress};
vm.runInContext('applyRuntime(snapshot); renderRunProgress();', context);
assert.equal(elements.get('mph-pct').textContent, '17.2%');
assert.equal(elements.get('mph-dist').textContent, '0.36 / 2.16 KM');
assert.equal(elements.get('mph-time').textContent, '01:38 / 09:04');
vm.runInContext('renderRunProgress(); renderRunProgress();', context);
assert.equal(elements.get('mph-pct').textContent, '17.2%');
assert.equal(context.cometT, 49 / 290);

context.snapshot = {running: true, kind: 'managed', dry_run: false, elapsed_s: 9000, progress: null};
vm.runInContext('applyRuntime(snapshot); renderRunProgress();', context);
assert.equal(elements.get('mph-pct').textContent, '0.0%');
assert.equal(context.cometT, 0);
console.log('UI progress follows confirmed uploads, independent of elapsed clock and repeated frames.');
