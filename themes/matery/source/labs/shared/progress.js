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
  // Only known course URLs and scene IDs can be transferred, never arbitrary storage keys.
  function transfer(courses, catalog, root) {
    const urls = new Map(Object.values(courses).flatMap(c => c.articles).map(url => [url.slice(root.length), url]));
    const labs = new Map(catalog.map(l => [l.id, l.branches]));
    const integer = n => Number.isSafeInteger(n) && n >= 0;
    function check(ok) { if (!ok) throw new Error('备份格式有误，或包含本站未收录的文章或实验。'); }
    function clean(kind, item) {
      check(item && typeof item.id === 'string' && integer(item.ts) && item.ts <= Date.now()+300000);
      const {id, ts} = item;
      if (kind === 'post') {
        const {title, position = 0, read = false} = item;
        check(urls.has(id) && typeof title === 'string' && title.length <= 512 && typeof read === 'boolean' &&
          Number.isFinite(position) && position >= 0 && position <= 1);
        return {id, ts, title, position, read};
      }
      const {step, total, finished = false, answer, right = 0, wrong = 0, branch = 0, values = {}} = item;
      check(labs.has(id) && integer(total) && total <= 100000 && integer(step) && step > 0 && step <= total &&
        typeof finished === 'boolean' && (answer === undefined || typeof answer === 'boolean') &&
        integer(right) && integer(wrong) && Number.isInteger(branch) && branch >= -1 && branch < labs.get(id) &&
        values && typeof values === 'object' && !Array.isArray(values));
      for (const [name, n] of Object.entries(values)) {
        check(['setting','ack','oldAmount','newAmount'].includes(name) && Number.isFinite(n));
      }
      return {id, ts, step, total, finished, answer, right, wrong, branch, values};
    }
    function dump() {
      const post = list('post').filter(p => typeof p.id === 'string' && p.id.startsWith(root) && urls.has(p.id.slice(root.length)))
        .map(p => clean('post', {...p, id:p.id.slice(root.length)}));
      const lab = list('lab').filter(l => labs.has(l.id)).map(l => clean('lab',l));
      return {version:1, post, lab};
    }
    function restore(data) {
      check(data?.version === 1 && Array.isArray(data.post) && Array.isArray(data.lab));
      const updates = new Map();
      for (const kind of ['post','lab']) {
        for (const raw of data[kind]) {
          const item = clean(kind,raw);
          if (kind === 'post') item.id = urls.get(item.id);
          const name = key(kind,item.id);
          check(!updates.has(name));
          updates.set(name,item);
        }
      }
      let written = 0;
      for (const [name,item] of updates) {
        if (get(name).ts >= item.ts) continue;
        // Do not replay quiz answers via save(): they were already counted.
        localStorage.setItem(name, JSON.stringify(item));
        written++;
      }
      return written;
    }
    return {dump, restore};
  }
  return {save, list, clear, transfer, read:(kind,id) => get(key(kind,id))};
})();
