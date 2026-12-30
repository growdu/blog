'use strict';
// One key per resource so an open article never overwrites another tab's quiz.
window.StudyProgress = (() => {
  const prefix = 'growdu:study:v1:';
  const key = (kind, id) => prefix+kind+':'+id;
  function get(name) {
    try {
      const value = JSON.parse(localStorage.getItem(name));
      if (value && typeof value === 'object' && !Array.isArray(value)) return value;
    } catch (_) { /* unavailable storage or a broken record */ }
    return {};
  }
  function save(kind, id, change) {
    const name = key(kind,id);
    const item = {...get(name), ...change, id, ts:Date.now()};
    if (kind === 'lab') {
      if (change.step === change.total && change.total > 0) item.finished = true;
      if (typeof change.answer === 'boolean') {
        const field = change.answer ? 'right' : 'wrong';
        item[field] = (Number(item[field]) || 0)+1;
      }
    }
    try { localStorage.setItem(name, JSON.stringify(item)); return true; }
    catch (_) { return false; }
  }
  function list(kind) {
    const start = kind === 'bookmark' ? 'growdu:bm:' : prefix+kind+':';
    try {
      return Object.keys(localStorage).filter(k => k.startsWith(start)).map(get)
        .filter(item => Number.isFinite(item.ts)).sort((a,b) => b.ts-a.ts);
    } catch (_) { return []; }
  }
  function clear() {
    for (const k of Object.keys(localStorage)) if (k.startsWith(prefix)) localStorage.removeItem(k);
  }
  return {save, list, clear, read:(kind,id) => get(key(kind,id))};
})();
