(function installConnectionState(root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.ConnectionState = factory();
})(globalThis, function connectionStateModule() {
  'use strict';

  function create({ request, onOffline, onUpdate, isHidden, schedule = setTimeout, cancel = clearTimeout }) {
    let cursor = 0;
    let failures = 0;
    let offline = false;
    let inFlight = false;
    let signedOut = false;
    let timer;

    async function poll() {
      inFlight = true;
      let delay = 2500;
      try {
        let result;
        try {
          result = await request(cursor);
          if (!Array.isArray(result?.events) || !Number.isSafeInteger(result.event_cursor)) {
            throw new Error('本地服务返回了无效的事件数据。');
          }
        } catch (error) {
          if (error.status === 401) signedOut = true;
          else if (error.status === 403) failures = 0;
          else if (!offline && ++failures === 2) {
            offline = true;
            onOffline();
          }
          return;
        }

        const reconnected = offline;
        offline = false;
        failures = 0;
        const last = result.events.at(-1);
        // The server may replay a new stream from zero. Don't skip unread batches.
        cursor = last ? last.id : Math.min(cursor, result.event_cursor);
        delay = isHidden() ? 3500 : (result.running || result.install?.running || last) ? 350 : 1400;
        await onUpdate(result, reconnected);
      } finally {
        inFlight = false;
        if (!signedOut) timer = schedule(() => {
          timer = undefined;
          return poll();
        }, delay);
      }
    }

    function retry() {
      if (inFlight || signedOut) return;
      if (timer !== undefined) {
        cancel(timer);
        timer = undefined;
      }
      return poll();
    }

    return { start(initialCursor) { cursor = initialCursor; return retry(); }, retry };
  }

  return { create };
});
