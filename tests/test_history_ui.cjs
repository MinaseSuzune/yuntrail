const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../launcher/ui/atelier.js'), 'utf8');
const calls = [];
const state = {chamber: 'gallery', selectedTaskId: '42', historyRecords: [], historyChecked: false,
               historyLoading: false, historyError: '', runtime: {running: false}};
const select = {options: [], value: '',
  get selectedOptions() { return this.options.filter(option => option.value === this.value); },
  replaceChildren() { this.options = []; }, append(option) { this.options.push(option); }};
let reply = async (url, data) => {
  if (url === '/api/account/select-task') return {settings: {selected_task_id: data.task_id}};
  if (url === '/api/history/terms') return {session_id: 'test-session', terms: [{key: 'term-1', label: '测试学期'}]};
  return {records: [{key: 'record-1', distance_km: 2, date: '2026-01-01'}]};
};
const context = vm.createContext({
  state, calls, select,
  B: {readiness: {account: true}},
  historyVersion: 0, historySessionId: '', historyLoadPromise: null, historyLoadedAt: 0, actionPending: false,
  renderAll() {}, showToast() {}, formatDuration() { return ''; },
  applyBootstrap(data) { state.selectedTaskId = data.settings.selected_task_id; },
  window: {}, syncTerminalUI() {}, setViewMode() {},
  Option: function (label, value) { this.textContent = label; this.value = value; this.dataset = {}; },
  document: {getElementById() { return select; }, createElement() { return {dataset: {}}; }, querySelectorAll() { return []; }},
  async api(url, data) { calls.push([url, data]); return reply(url, data); },
});
for (const name of ['fetchTermRecords', 'loadHistory', 'ensureHistoryLoaded', 'querySelectedTerm', 'switchChamber', 'selectTask', 'runAction']) {
  const definition = source.match(new RegExp(`  (?:async )?function ${name}\\([^]*?\\n  \\}`));
  assert.ok(definition, `${name} must exist in the live UI`);
  vm.runInContext(definition[0], context);
}

async function run() {
  vm.runInContext('window.__LIVE_LOAD_HISTORY__ = () => ensureHistoryLoaded()', context);
  await vm.runInContext('switchChamber("gallery"); historyLoadPromise', context);
  assert.equal(state.historyError, '');
  assert.equal(state.historyRecords[0].key, 'record-1');
  assert.equal(select.options[0].value, 'term-1');
  assert.equal(calls[1][1].term_key, 'term-1');
  await vm.runInContext('selectTask("43")', context);
  assert.equal(state.selectedTaskId, '43');
  assert.equal(calls.length, 3, 'task changes reuse account-level history');
  await vm.runInContext('ensureHistoryLoaded(true)', context);
  assert.equal(calls.length, 5, 'manual refresh still queries the server');

  select.options.push({value: 'old-term-2', textContent: '第二学期', dataset: {termIdentity: JSON.stringify(['第二学期', 'test-period'])}});
  select.value = 'old-term-2';
  reply = async (url) => url === '/api/history/terms'
    ? {session_id: 'refreshed-session', terms: [{key: 'new-term-1', label: '第一学期'},
        {key: 'new-term-2', label: '第二学期', period: 'test-period'}]}
    : {records: [{key: 'second-term-record', distance_km: 3}]};
  await vm.runInContext('ensureHistoryLoaded(true)', context);
  assert.equal(select.value, 'new-term-2', 'refresh preserves the chosen semester despite new opaque keys');
  await vm.runInContext('querySelectedTerm()', context);
  assert.equal(calls.at(-1)[1].term_key, 'new-term-2');
  assert.equal(state.historyRecords[0].key, 'second-term-record');
  assert.equal(state.historyLoading, false);

  vm.runInContext('historyLoadedAt = 0', context);
  let resume;
  reply = () => new Promise(resolve => { resume = resolve; });
  const beforeDuplicate = calls.length;
  const first = vm.runInContext('ensureHistoryLoaded()', context);
  const duplicate = vm.runInContext('ensureHistoryLoaded()', context);
  assert.equal(state.historyLoading, true);
  assert.equal(calls.length, beforeDuplicate + 1, 'repeated entry does not duplicate in-flight requests');
  vm.runInContext('historyVersion += 1; historySessionId = "new-account"; state.historyRecords = []', context);
  resume({session_id: 'old-account', terms: [{key: 'old-term'}]});
  await Promise.all([first, duplicate]);
  assert.equal(vm.runInContext('historySessionId', context), 'new-account');
  assert.equal(state.historyRecords.length, 0, 'stale account results are discarded');

  vm.runInContext('historyLoadPromise = null; state.historyChecked = false; state.historyLoading = false', context);
  reply = async () => { throw new Error('synthetic network failure'); };
  await vm.runInContext('ensureHistoryLoaded()', context);
  assert.equal(state.historyLoading, false);
  assert.equal(state.historyError, 'synthetic network failure');
  const attempts = calls.length;
  await vm.runInContext('ensureHistoryLoaded()', context);
  assert.equal(calls.length, attempts, 'failed auto-load waits for manual retry');
  reply = async () => ({session_id: 'empty-session', terms: []});
  await vm.runInContext('ensureHistoryLoaded(true)', context);
  assert.equal(state.historyError, '');
  assert.equal(state.historyChecked, true);
  assert.equal(state.historyRecords.length, 0);
  assert.equal(select.options[0].textContent, '没有可选学期');

  vm.runInContext('historyLoadedAt = 0; state.runtime.running = true;', context);
  const count = calls.length;
  await vm.runInContext('ensureHistoryLoaded()', context);
  assert.equal(calls.length, count, 'an active run defers background history queries');
  vm.runInContext('state.runtime.running = false; B.readiness.account = false;', context);
  await vm.runInContext('ensureHistoryLoaded()', context);
  assert.equal(calls.length, count, 'incomplete accounts do not query history');
  assert.match(source, /if \(name === 'gallery'\) window\.__LIVE_LOAD_HISTORY__\?\.\(\)/);
  assert.match(source, /intercept\('select-term', querySelectedTerm, 'change'\)/);
  console.log('Automatic history loading, cache reuse, retry, request deduplication, and stale-account isolation passed.');
}
run().catch(error => { console.error(error); process.exitCode = 1; });
