const assert = require('node:assert/strict');
const { test } = require('node:test');
const ConnectionState = require('../launcher/ui/connection_state.js');

const response = (event_cursor = 0, events = [], runtime = {}) => ({ event_cursor, events, ...runtime });
const fail = status => () => { throw Object.assign(new Error('request failed'), { status }); };

function harness(...replies) {
  const requests = [];
  const updates = [];
  const timers = new Map();
  let timerId = 0;
  let hidden = false;
  const connection = ConnectionState.create({
    request: after => {
      requests.push(after);
      const reply = replies.shift();
      return typeof reply === 'function' ? reply() : reply;
    },
    onOffline: () => updates.push('offline'),
    onUpdate: (reply, reconnected) => updates.push({ reconnected, reply }),
    isHidden: () => hidden,
    schedule: (callback, delay) => {
      timers.set(++timerId, { callback, delay });
      return timerId;
    },
    cancel: id => timers.delete(id),
  });
  return {
    connection, requests, updates, timers,
    setHidden: () => { hidden = true; },
    fire(delay) {
      assert.equal(timers.size, 1);
      const [id, timer] = timers.entries().next().value;
      assert.equal(timer.delay, delay);
      timers.delete(id);
      return timer.callback();
    },
  };
}

test('one miss is silent; a success resets the failure streak', async () => {
  const idle = response();
  const h = harness(fail(), idle, fail(), idle);
  await h.connection.start(0);
  assert.deepEqual(h.updates, []);
  await h.fire(2500);
  assert.deepEqual(h.updates, [{ reconnected: false, reply: idle }]);
  await h.fire(1400);
  assert.equal(h.updates.length, 1);
  h.setHidden();
  await h.fire(2500);
  assert.deepEqual(h.updates.at(-1), { reconnected: false, reply: idle });
  assert.equal([...h.timers.values()][0].delay, 3500);
});

test('two misses announce offline once; only a valid event reply announces recovery', async () => {
  const running = response(0, [], { running: true });
  const h = harness(fail(), fail(), { error: 'not JSON events' }, running, response());
  await h.connection.start(0);
  await h.fire(2500);
  assert.deepEqual(h.updates, ['offline']);
  await h.fire(2500);
  assert.deepEqual(h.updates, ['offline']);
  await h.fire(2500);
  assert.deepEqual(h.updates, ['offline', { reconnected: true, reply: running }]);
  await h.fire(350);
  assert.deepEqual(h.updates.at(-1), { reconnected: false, reply: response() });
});

test('manual retry cancels a scheduled retry and repeated clicks cannot overlap it', async () => {
  let resolveRequest;
  const reply = new Promise(resolve => { resolveRequest = resolve; });
  const h = harness(fail(), fail(), reply);
  await h.connection.start(0);
  await h.fire(2500);
  const pending = h.connection.retry();
  h.connection.retry();
  h.connection.retry();
  assert.deepEqual(h.requests, [0, 0, 0]);
  assert.equal(h.timers.size, 0);
  assert.deepEqual(h.updates, ['offline']);
  resolveRequest(response());
  await pending;
  assert.equal(h.timers.size, 1);
  assert.deepEqual(h.updates.at(-1), { reconnected: true, reply: response() });
});

test('401 hands over to login instead of reporting offline or retrying', async () => {
  const h = harness(fail(), fail(401));
  await h.connection.start(0);
  await h.fire(2500);
  h.connection.retry();
  assert.deepEqual(h.updates, []);
  assert.deepEqual(h.requests, [0, 0]);
  assert.equal(h.timers.size, 0);
});

test('403 is not a disconnect and breaks the consecutive failure streak', async () => {
  const h = harness(fail(), fail(403), fail(), response());
  await h.connection.start(0);
  await h.fire(2500);
  await h.fire(2500);
  assert.deepEqual(h.updates, []);
  await h.fire(2500);
  assert.deepEqual(h.updates, [{ reconnected: false, reply: response() }]);
});

test('after a restart, replayed events advance by batch, not by stream high-water mark', async () => {
  const firstBatch = response(4, [{ id: 1 }, { id: 2 }]);
  const lastBatch = response(4, [{ id: 3 }, { id: 4 }]);
  const h = harness(fail(), fail(), firstBatch, lastBatch, response(4));
  await h.connection.start(1300);
  await h.fire(2500);
  await h.fire(2500);
  await h.fire(350);
  await h.fire(350);
  assert.deepEqual(h.requests, [1300, 1300, 1300, 2, 4]);
  assert.deepEqual(h.updates.slice(0, 3), [
    'offline', { reconnected: true, reply: firstBatch }, { reconnected: false, reply: lastBatch },
  ]);
});

test('a restarted server with no events yet resets the cursor to zero', async () => {
  const h = harness(response(), response(1, [{ id: 1 }]));
  await h.connection.start(1300);
  await h.fire(1400);
  assert.deepEqual(h.requests, [1300, 0]);
  assert.deepEqual(h.updates.at(-1).reply.events, [{ id: 1 }]);
});
