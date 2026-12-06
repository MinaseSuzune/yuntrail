const assert = require('node:assert/strict');
const HistoryView = require('../launcher/ui/history_view.js');

const terms = (session, secondLabel = '秋季') => ({
  session_id: session,
  terms: [
    { key: session + '-spring', identity: 'spring', label: '春季' },
    { key: session + '-fall', identity: 'fall', label: secondLabel },
  ],
});
const callRecord = (session_id, term_key) => ({ session_id, term_key });

async function testHistory() {
  let now = 100;
  let reply = terms('first');
  let badRecord = false;
  let expired = false;
  let calls = [];
  const view = HistoryView.create(async (path, body) => {
    calls.push([path, body]);
    if (path.endsWith('/terms')) return reply;
    if (expired && body.session_id === 'first') {
      const error = new Error('expired');
      error.kind = 'history_expired';
      throw error;
    }
    if (badRecord) throw new Error('records unavailable');
    return { records: [body.term_key] };
  }, () => {}, () => now);

  const first = view.refresh();
  assert.equal(view.refresh(), first, 'overlapping automatic loads reuse the request');
  assert.equal(await first, true);
  assert.equal(view.snapshot.selected, 'first-spring');
  assert.deepEqual(calls[1][1], callRecord('first', 'first-spring'));
  assert.equal(await view.refresh(), false, 'local cache avoids another lookup');
  await view.select('first-fall');
  assert.equal(view.snapshot.selected, 'first-fall');

  reply = terms('second', '秋季更名');
  badRecord = true;
  assert.equal(await view.refresh(true), false);
  assert.equal(view.snapshot.sessionId, 'first');
  assert.deepEqual(view.snapshot.records, ['first-fall'], 'failure must preserve last displayed rows');
  assert.equal(view.snapshot.error, 'records unavailable');
  badRecord = false;

  expired = true;
  assert.equal(await view.select('first-fall'), true, 'server expiry should recover the same semester');
  assert.equal(view.snapshot.selected, 'second-fall');
  assert.deepEqual(view.snapshot.records, ['second-fall']);
  assert.deepEqual(calls.at(-1)[1], callRecord('second', 'second-fall'));

  reply = terms('third');
  now += 30 * 60 * 1000;
  assert.equal(await view.select('second-spring'), true, 'a change after TTL restores the requested semester');
  assert.equal(view.snapshot.selected, 'third-spring');

  view.invalidate();
  assert.equal(view.snapshot.sessionId, '');
  assert.deepEqual(view.snapshot.records, []);
  assert.equal(view.snapshot.loading, false);

  let finishOldTerms;
  const stale = HistoryView.create(path => {
    if (!path.endsWith('/terms')) throw new Error('a stale account should not load records');
    return new Promise(resolve => { finishOldTerms = resolve; });
  }, () => {});
  const prior = stale.refresh();
  await Promise.resolve();
  stale.invalidate();
  finishOldTerms(terms('previous-account'));
  assert.equal(await prior, false);
  assert.deepEqual(stale.snapshot.terms, []);
  assert.equal(stale.snapshot.loading, false);
}

testHistory().then(() => console.log('History cache, failed refresh, TTL recovery and stale-account isolation passed.'))
  .catch(error => { console.error(error); process.exitCode = 1; });
