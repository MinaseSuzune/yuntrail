(function installHistoryView(root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.HistoryView = factory();
})(globalThis, function historyViewModule() {
  'use strict';

  const TTL_MS = 30 * 60 * 1000;

  function identity(term) {
    return term.identity || JSON.stringify([term.label, term.period]);
  }

  function create(request, render, clock = Date.now) {
    const empty = () => ({
      sessionId: '', terms: [], selected: '', records: [], checked: false, loading: false, error: '', loadedAt: 0,
    });
    let view = empty();
    let generation = 0;
    let pending = null;

    function publish(updates) {
      view = { ...view, ...updates };
      render(view);
    }

    function invalidate() {
      generation += 1;
      pending = null;
      view = empty();
      render(view);
    }

    function update(work) {
      if (pending) return pending;
      const revision = generation;
      publish({ loading: true, error: '' });
      pending = Promise.resolve().then(() => work(revision))
        .then(result => {
          if (!result || revision !== generation) return false;
          publish({ ...result, checked: true });
          return true;
        })
        .catch(error => {
          if (revision === generation) publish({ error: error.message || String(error) });
          return false;
        })
        .finally(() => {
          if (revision === generation) {
            pending = null;
            publish({ loading: false });
          }
        });
      return pending;
    }

    async function records(sessionId, key) {
      const reply = await request('/api/history/records', { session_id: sessionId, term_key: key });
      return Array.isArray(reply.records) ? reply.records : [];
    }

    async function load(semester, revision) {
      const loadedAt = clock();
      const reply = await request('/api/history/terms', {});
      if (revision !== generation) return null;
      const terms = Array.isArray(reply.terms) ? reply.terms : [];
      const selected = terms.find(term => identity(term) === semester) || terms[0];
      const rows = selected ? await records(reply.session_id, selected.key) : [];
      return { sessionId: reply.session_id, terms, selected: selected?.key || '', records: rows, loadedAt };
    }

    function refresh(force = false) {
      if (pending) return pending;
      if (!force && (view.error || (view.checked && clock() - view.loadedAt < TTL_MS))) return Promise.resolve(false);
      const current = view.terms.find(term => term.key === view.selected);
      return update(revision => load(current ? identity(current) : '', revision));
    }

    function select(key) {
      const term = view.terms.find(item => item.key === key);
      if (!term) return refresh(true);
      const sessionId = view.sessionId;
      return update(async revision => {
        if (!sessionId || clock() - view.loadedAt >= TTL_MS) return load(identity(term), revision);
        try {
          return { selected: key, records: await records(sessionId, key) };
        } catch (error) {
          if (error.kind === 'history_expired' && revision === generation) return load(identity(term), revision);
          throw error;
        }
      });
    }

    return { refresh, select, invalidate, get snapshot() { return view; } };
  }

  return { create };
});
