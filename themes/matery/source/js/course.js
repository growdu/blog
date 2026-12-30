// The Markdown stays complete for readers without JS and for old deep links.
(() => {
  const body = document.getElementById('articleContent');
  const {view, root} = document.currentScript.dataset;
  if (view === 'collection') {
    const jump = document.createElement('div');
    jump.className = 'course-jump';
    for (const [id, label] of [['start-chain','主线阅读'], ['route','推荐路线'],
      ['tasks','按任务查找'], ['series-map','系列目录'], ['选一个问题开始','互动实验']]) {
      if (!document.getElementById(id)) continue;
      const a = document.createElement('a');
      a.href = '#' + id;
      a.textContent = label;
      jump.append(a);
    }
    body.querySelector('h1').after(jump);
    const routes = document.getElementById('study-routes');
    if (routes) jump.after(routes);

    // Hexo wraps one or more legacy anchors in a paragraph before the heading.
    for (const h of [...body.querySelectorAll(':scope > h2')].reverse()) {
      const fold = document.createElement('details');
      fold.className = 'path-fold';
      const summary = document.createElement('summary');
      const before = h.previousElementSibling;
      h.before(fold);
      fold.append(summary);
      if (before?.matches('p') && !before.textContent.trim() && before.querySelector('a[id]')) {
        summary.append(before);
      }
      summary.append(h);
      while (fold.nextSibling && !fold.nextSibling.classList?.contains('path-fold')) {
        fold.append(fold.nextSibling);
      }
    }
    for (const table of body.querySelectorAll('table')) {
      const labels = [...table.querySelectorAll('thead th')].map(th => th.textContent);
      for (const td of table.querySelectorAll('td')) td.dataset.label = labels[td.cellIndex] || '';
    }
    body.classList.add('course-ready');
    function reveal() {
      let id;
      try { id = decodeURIComponent(location.hash.slice(1)); } catch { return; }
      const target = document.getElementById(id);
      const fold = target?.closest('details.path-fold');
      if (!fold) return;
      fold.open = true;
      (target.closest('summary') || target).scrollIntoView();
    }
    reveal();
    window.addEventListener('hashchange', reveal);
    body.addEventListener('click', e => {
      if (location.hash && e.target.closest('a')?.hash === location.hash) reveal();
    });
  }

  // The shared progress script follows this page in the layout.
  window.addEventListener('DOMContentLoaded', () => {
    const store = window.StudyProgress;
    if (!store) return;
    for (const path of body.querySelectorAll('[data-route]')) {
      const urls = JSON.parse(path.dataset.route);
      const pending = urls.filter(url => !store.read('post', url).read);
      const link = path.querySelector('.route-next');
      const url = pending[0] || urls[0];
      link.href = url + (pending.length && store.read('post', url).position ? '#study-resume' : '');
      link.textContent = `已读 ${urls.length-pending.length} / ${urls.length} · ` +
        (!pending.length ? '重新回顾' : pending.length === urls.length ? '开始阅读' : '继续下一篇');
    }
    const box = document.getElementById('series-progress');
    const lessons = new Map(JSON.parse(box?.dataset.lessons || '[]').map(url => [decodeURIComponent(url), url]));
    const seen = new Set();
    let count = 0, next;
    for (const a of body.querySelectorAll('a[href]')) {
      if (a.origin !== location.origin) continue;
      if (a.pathname.startsWith(root + 'labs/') && a.hash) {
        const id = a.pathname.slice(root.length).split('/')[1] + '.' + a.hash.slice(1);
        const lab = store.read('lab', id);
        if (lab.total) a.after(lab.finished ? '（已完成）' : `（第 ${lab.step}/${lab.total} 步）`);
      }
      if (!box) continue;
      let path;
      try { path = decodeURIComponent(a.pathname); } catch { continue; }
      const url = lessons.get(path);
      if (!url) continue;
      const p = store.read('post', url);
      a.after(p.read ? '（已读）' : p.position ? `（读到 ${Math.round(p.position*100)}%）` : '（未读）');
      if (seen.has(url)) continue;
      seen.add(url);
      if (p.read) count++;
      else if (!next) {
        next = document.createElement('a');
        next.href = url + (p.position ? '#study-resume' : '');
        next.textContent = (p.position ? '继续阅读：' : '下一篇：') + a.textContent;
      }
    }
    if (!box) return;
    box.querySelector('span').textContent = `已读 ${count} / ${lessons.size}`;
    const summary = document.getElementById('series-summary');
    if (next) summary.before(next);
    if (count === lessons.size) {
      summary.open = true;
      summary.querySelector('summary').textContent = '本系列已读完 · 回顾与复习';
    }
    for (const a of summary.querySelectorAll('[data-exercise]')) {
      const lab = store.read('lab', a.dataset.exercise);
      if (!lab.total) a.append('（未开始）');
      if (lab.answer === false) a.append(' · 建议再答一次');
    }
    body.querySelector('h1').after(box);
  });
})();
