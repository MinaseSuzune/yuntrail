const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const modulePath = path.join(__dirname, '../launcher/ui/run_view.js');
const source = fs.readFileSync(modulePath, 'utf8');
const RunView = require(modulePath);

assert.equal(typeof RunView.create, 'function', 'the CommonJS entry point exports the view factory');

const browser = {window: null};
browser.window = browser;
vm.runInNewContext(source, browser, {filename: 'run_view.js'});
assert.equal(typeof browser.RunView.create, 'function', 'the classic browser script exposes window.RunView');

function runtime(uploaded, overrides = {}) {
  return {
    running: true,
    kind: 'managed',
    dry_run: false,
    run_mode: 'live',
    phase: 'uploading',
    outcome: null,
    status: '上传中',
    job_start_cursor: 7,
    progress: {
      uploaded_points: uploaded,
      point_count: 100,
      percent: uploaded,
      distance_km: uploaded / 50,
      total_distance_km: 2,
      route_time_s: uploaded * 10,
      duration_s: 1000,
      plan_id: 'plan-a'
    },
    ...overrides
  };
}

const view = RunView.create({durationMs: 280});
let frame = view.sync(runtime(10), 0);
assert.equal(frame.visible, true);
assert.equal(frame.confirmed.uploaded_points, 10);
assert.equal(frame.confirmed.percent, 10);
assert.equal(frame.visual.uploaded_points, 10);
assert.equal(frame.animating, false);

frame = view.sync(runtime(20), 1000);
assert.equal(frame.confirmed.uploaded_points, 20, 'labels expose the server-confirmed checkpoint immediately');
assert.equal(frame.confirmed.distance_km, 0.4);
assert.equal(frame.visual.uploaded_points, 10, 'visuals start at the previous rendered checkpoint');
assert.equal(frame.visual.percent, 10);
assert.equal(frame.animating, true);

frame = view.sample(1140);
assert.ok(frame.visual.uploaded_points > 10, 'rAF samples advance the visual checkpoint');
assert.ok(frame.visual.uploaded_points < 20, 'visual progress approaches without teleporting');
assert.ok(frame.visual.uploaded_points <= frame.confirmed.uploaded_points, 'visuals never pass confirmation');
const midFrame = frame.visual.uploaded_points;

frame = view.sync(runtime(20), 1150);
assert.ok(frame.visual.uploaded_points > midFrame, 'identical polling preserves the running animation');
frame = view.sample(1280);
assert.equal(frame.visual.uploaded_points, 20, 'the visual catches up inside the short window');
assert.equal(frame.animating, false);

frame = view.sync(runtime(30), 2000);
frame = view.sync(runtime(30, {
  running: false,
  kind: 'idle',
  phase: 'finished',
  outcome: 'rejected',
  exit_code: 1,
  status: '运行失败'
}), 2050);
assert.equal(frame.visible, true, 'a failed final runtime retains its latest confirmed progress');
assert.equal(frame.phase, 'finished');
assert.equal(frame.outcome, 'rejected');
assert.equal(frame.confirmed.uploaded_points, 30);
assert.equal(frame.animating, true, 'failure does not freeze a speculative or partial value');
assert.ok(frame.visual.uploaded_points <= frame.confirmed.uploaded_points);
frame = view.sample(2300);
assert.equal(frame.visual.uploaded_points, 30, 'failure settles on the same confirmed final point');

frame = view.sync(runtime(40), 2500);
frame = view.sync(runtime(40, {
  running: false,
  kind: 'idle',
  phase: 'stopping',
  outcome: 'stopped',
  status: '已停止'
}), 2520);
assert.equal(frame.visible, true, 'a stopped run also keeps its confirmed progress');
assert.equal(frame.outcome, 'stopped');
assert.equal(frame.confirmed.uploaded_points, 40);
frame = view.sample(2800);
assert.equal(frame.visual.uploaded_points, 40, 'stop settles on the same confirmed final point');

const restored = RunView.create({durationMs: 280});
frame = restored.sync(runtime(40, {
  progress: {
    ...runtime(40).progress,
    animation: {
      from: {uploaded_points: 20},
      duration_s: 90,
      elapsed_s: 87,
      frozen: true
    }
  }
}), 5000);
assert.equal(frame.confirmed.uploaded_points, 40, 'refresh recovery never changes confirmed labels');
assert.equal(frame.visual.uploaded_points, 20, 'refresh can resume from the last confirmed anchor');
assert.equal(frame.animating, true);
frame = restored.sample(5280);
assert.equal(frame.visual.uploaded_points, 40, 'refresh recovery uses the same short local window');

frame = restored.sync(runtime(40, {
  running: false,
  kind: 'idle',
  dry_run: true,
  run_mode: 'offline',
  phase: 'finished',
  outcome: 'offline_ok',
  status: '离线检查完成'
}), 6000);
assert.equal(frame.visible, false, 'offline completion is never shown as a formal run');
assert.equal(frame.dryRun, true);
assert.equal(frame.runMode, 'offline');
assert.equal(frame.phase, 'finished');
assert.equal(frame.outcome, 'offline_ok', 'offline result remains available to phase/outcome labels');

frame = restored.sync(runtime(50, {
  running: false,
  kind: 'idle',
  job_start_cursor: 9,
  run_mode: 'live',
  phase: 'finished',
  outcome: 'accepted',
  status: '打卡已受理'
}), 7000);
assert.equal(frame.visible, true, 'successful terminal progress remains visible');
assert.equal(frame.running, false);
assert.equal(frame.phase, 'finished');
assert.equal(frame.outcome, 'accepted');
assert.equal(frame.confirmed.uploaded_points, 50);
assert.equal(frame.visual.uploaded_points, 50, 'a new terminal run cannot inherit a previous run animation');

frame = restored.sync(runtime(0, {job_start_cursor: 10}), 8000);
assert.equal(frame.confirmed.uploaded_points, 0, 'a new run resets to its own confirmed checkpoint');
assert.equal(frame.visual.uploaded_points, 0);

frame = restored.sync(runtime(0, {job_start_cursor: 10, phase: 'checking_finish'}), 8500);
assert.equal(frame.phase, 'checking_finish', 'the finishing-check phase is preserved for UI labels');

frame = restored.sync(runtime(0, {
  job_start_cursor: 10,
  phase: 'preflight',
  progress: {...runtime(0).progress, uploaded_points: 101, point_count: 100}
}), 9000);
assert.equal(frame.visible, false, 'malformed over-confirmed snapshots cannot enter the view');
assert.equal(frame.confirmed, null);

const legacy = RunView.create();
frame = legacy.sync({
  running: false,
  kind: 'idle',
  dry_run: false,
  job_start_cursor: 99,
  progress: {
    uploaded_points: 5,
    point_count: 10,
    percent: 50,
    distance_km: 1,
    total_distance_km: 2,
    route_time_s: 100,
    duration_s: 200,
    plan_id: 'legacy-plan'
  }
}, 0);
assert.equal(frame.visible, true, 'the legacy server snapshot still opens the formal progress view');
assert.equal(frame.confirmed.percent, 50);
assert.equal(frame.confirmed.plan_id, 'legacy-plan');

console.log('Browser and Node loading, confirmed values, short-window visual tracking, reload recovery, terminal outcomes, offline hiding, and legacy snapshots passed.');
