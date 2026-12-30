(() => {
  'use strict';
  const store = window.StudyProgress;
  if (!store) return;
  const root = document.currentScript.dataset.root;
  const el = id => document.getElementById(id);
  function local(path) {
    if (!path || typeof path !== 'string') return '';
    try {
      const url = new URL(path, location.origin);
      return url.protocol === location.protocol && url.origin === location.origin && url.pathname.startsWith(root) ? url.href : '';
    } catch (_) { return ''; }
  }
  function resume(post) {
    const href = local(post.id);
    return href && (post.position && !post.read ? href+'#study-resume' : href);
  }
  function article(box) {
    const {url, title} = box.dataset;
    const body = el('articleContent');
    const last = store.read('post',url);
    const toggle = el('study-read');
    if (!store.save('post',url,{title})) return;
    toggle.hidden = false;
    function show(read) {
      toggle.setAttribute('aria-pressed',String(read));
      toggle.textContent = read ? '已读 · 撤销' : '标为已读';
    }
    show(!!last.read);
    toggle.onclick = () => {
      const read = !store.read('post',url).read;
      if (store.save('post',url,{read})) show(read);
    };
    const distance = () => Math.max(1, body.offsetHeight-innerHeight+90);
    function restore() {
      scrollBy({top:body.getBoundingClientRect().top-90+distance()*last.position, behavior:'instant'});
    }
    if (last.position > 0 && last.position <= 1 && !last.read) {
      if (location.hash === '#study-resume') {
        if (document.readyState === 'complete') restore();
        else addEventListener('load', restore, {once:true});
      } else if (!location.hash) {
        const button = document.createElement('button');
        button.className = 'study-continue';
        button.textContent = `从上次的 ${Math.round(last.position*100)}% 继续阅读`;
        button.onclick = () => { button.remove(); restore(); };
        body.before(button);
      }
    }
    let timer, moved = false;
    function save() {
      clearTimeout(timer);
      if (!moved) return;
      moved = false;
      const position = Math.max(0,Math.min(1,(90-body.getBoundingClientRect().top)/distance()));
      store.save('post',url,{title,position});
    }
    addEventListener('scroll', () => {
      moved = true;
      clearTimeout(timer);
      timer = setTimeout(save,350);
    }, {passive:true});
    addEventListener('pagehide',save);
  }
  function hub() {
    const cards = Array.from(document.querySelectorAll('.lab-catalog > section'));
    const q = el('lab-query'), group = el('lab-collection'), level = el('lab-level');
    function update() {
      let count = 0;
      const query = q.value.trim().toLowerCase();
      for (const card of cards) {
        const data = card.dataset;
        card.hidden = !!((group.value && data.collection !== group.value) ||
          (level.value && data.level !== level.value) ||
          ![data.key,data.terms,card.textContent].join(' ').toLowerCase().includes(query));
        if (!card.hidden) count++;
      }
      el('lab-count').textContent = count ? `${count} 个实验` : '没有匹配项，请换个关键词或取消筛选。';
    }
    q.oninput = group.onchange = level.onchange = update;
    const recent = el('lab-recent');
    for (const lab of store.list('lab').slice(0,3)) {
      const card = cards.find(c => c.dataset.key === lab.id);
      if (!card) continue;
      if (recent.hidden) recent.append('最近实验：');
      recent.hidden = false;
      recent.append(card.querySelector('h2 a').cloneNode(true),'　');
    }
    update();
  }
  async function study() {
    const status = el('study-status');
    try { void localStorage.length; }
    catch (_) { status.textContent = '当前浏览器不允许读取本地记录。'; return; }
    const clear = el('study-clear');
    clear.hidden = false;
    clear.onclick = () => {
      if (!confirm('清除这台设备上的阅读和实验记录？收藏会保留。')) return;
      try { store.clear(); location.reload(); }
      catch (_) { status.textContent = '浏览器不允许清除记录。'; }
    };
    function row(list,title,path,note='') {
      const href = local(path);
      if (!href) return;
      const li = document.createElement('li'), a = document.createElement('a');
      a.href = href;
      a.textContent = title;
      li.append(a, '　'+note);
      el('study-'+list).append(li);
    }
    const posts = store.list('post');
    for (const post of posts.slice(0,12)) {
      row('recent',post.title,resume(post),post.read ? '已读' : post.position ? `续读 ${Math.round(post.position*100)}%` : '访问过');
    }
    for (const bm of store.list('bookmark')) {
      if (typeof bm.path === 'string') row('bookmarks',bm.title,root+bm.path.replace(/^\/+/,''));
    }
    async function json(path) {
      const response = await fetch(root+path);
      if (!response.ok) throw new Error(path);
      return response.json();
    }
    const results = await Promise.allSettled([
      json('study/courses.json').then(({courses,spines}) => {
        const visits = new Map(posts.map(p => [p.id,p]));
        for (const [id,course] of Object.entries({...spines,...courses})) {
          const seen = course.articles.filter(a => visits.has(a));
          if (!seen.length) continue;
          const count = seen.filter(a => visits.get(a).read).length;
          row('courses', (course.url ? '' : '主线 · ')+course.title, course.url || root+'learning/'+id+'/',
              `已读 ${count} / ${course.articles.length}`);
        }
      }),
      json('labs/catalog.json').then(catalog => {
        const labs = new Map(catalog.map(l => [l.id,l]));
        for (const entry of store.list('lab')) {
          const lab = labs.get(entry.id);
          if (!lab) continue;
          const note = (entry.finished ? '已走完' : `第 ${entry.step} / ${entry.total} 步`)+
            (entry.right || entry.wrong ? ` · 答对 ${entry.right||0} 次，答错 ${entry.wrong||0} 次` : ' · 暂无答题记录');
          row('labs',lab.title,lab.url,note);
          if (entry.answer === false) row('review',lab.title,lab.url,lab.question);
        }
      })
    ]);
    if (results.some(r => r.status === 'rejected')) status.textContent = '部分目录未加载，请稍后刷新。';
    for (const ul of el('study-home').querySelectorAll('ul:empty')) {
      const li = document.createElement('li');
      li.textContent = '暂无记录';
      ul.append(li);
    }
  }
  if (el('study-article')) article(el('study-article'));
  if (el('lab-hub')) hub();
  if (el('study-home')) study();
  if (el('study-resume')) {
    const post = store.list('post').find(p => !p.read && p.position > 0 && resume(p));
    if (post) {
      el('study-resume').href = resume(post);
      el('study-resume').title = post.title;
      el('study-resume').textContent = `继续阅读 ${Math.round(post.position*100)}%`;
      el('study-resume').setAttribute('aria-label', '继续阅读：'+post.title);
    }
  }
})();
