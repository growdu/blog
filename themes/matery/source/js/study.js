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
    for (const lab of body.querySelectorAll('.inline-lab')) {
      const details = lab.querySelector('details');
      details.ontoggle = () => {
        // Closing the experiment must also stop any running playback.
        if (!details.open) return details.querySelector('iframe')?.remove();
        const frame = document.createElement('iframe');
        const src = new URL(lab.querySelector('a').href);
        src.searchParams.set('embed', '1');
        frame.title = details.querySelector('summary').textContent;
        frame.allowFullscreen = true;
        frame.src = src.href;
        details.append(frame);
      };
    }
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
  function labLink(url, entry) {
    const href = new URL(url, location.origin);
    if (entry.step && !entry.finished) href.searchParams.set('resume','1');
    return href.href;
  }
  function hub() {
    const cards = [...document.querySelectorAll('.lab-catalog > section')];
    const q = el('lab-query'), groups = el('lab-groups'), level = el('lab-level'), more = el('lab-more');
    const recent = el('lab-recent');
    let group = '', limit = 12;
    for (const entry of store.list('lab')) {
      const card = cards.find(c => c.dataset.key === entry.id);
      if (!card || !entry.total) continue;
      const note = entry.finished ? '已完成' : `第 ${entry.step} / ${entry.total} 步`;
      const status = document.createElement('strong');
      status.textContent = note + (entry.answer === false ? ' · 待复习' : '');
      card.prepend(status);
      if (entry.finished || entry.step < 2) continue;
      const link = card.querySelector('h2 a');
      link.href = labLink(link.href, entry);
      if (recent.childElementCount >= 3) continue;
      if (recent.hidden) recent.append('继续实验');
      recent.hidden = false;
      const resume = link.cloneNode(true);
      resume.append(' '+note);
      recent.append(resume);
    }
    function update() {
      let count = 0;
      const query = q.value.trim().toLowerCase();
      for (const card of cards) {
        const data = card.dataset;
        const match = (!group || (group === 'featured' ? data.featured === 'true' : data.collection === group)) &&
          (!level.value || data.level === level.value) &&
          [data.key,data.terms,card.textContent].join(' ').toLowerCase().includes(query);
        if (match) count++;
        card.hidden = !match || count > limit;
      }
      more.hidden = count <= limit;
      el('lab-count').textContent = count ? `共 ${count} 个实验 · 已显示 ${Math.min(count,limit)} 个` : '没有匹配项，请换个关键词或取消筛选。';
    }
    groups.hidden = false;
    const collection = el('lab-collection');
    function select(value) {
      group = value;
      collection.value = value === 'featured' ? '' : value;
      for (const b of groups.querySelectorAll('button')) b.setAttribute('aria-pressed', String(b.dataset.group === value));
      limit = 12;
      update();
    }
    collection.onchange = () => select(collection.value);
    groups.onclick = e => { if (e.target.matches('button')) select(e.target.dataset.group); };
    more.onclick = () => { limit += 12; update(); };
    q.oninput = level.onchange = () => { limit = 12; update(); };
    update();
  }
  function backup(courses, catalog, status) {
    const transfer = store.transfer(courses,catalog,root);
    const file = el('study-file');
    el('study-import').disabled = el('study-export').disabled = false;
    el('study-export').onclick = () => {
      try {
        const blob = new Blob([JSON.stringify(transfer.dump())], {type:'application/json'});
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = 'growdu-study.json';
        a.click();
        setTimeout(() => URL.revokeObjectURL(a.href), 1000);
      } catch { status.textContent = '导出失败，请检查本地记录。'; }
    };
    el('study-import').onclick = () => file.click();
    file.onchange = async () => {
      const selected = file.files[0];
      if (!selected) return;
      file.value = '';
      if (selected.size > 2*1024*1024) { status.textContent = '备份文件不能超过 2 MB。'; return; }
      try {
        const data = JSON.parse(await selected.text());
        if (!confirm('合并学习进度？每项保留最新记录。')) return;
        const count = transfer.restore(data);
        if (count) location.reload();
        else status.textContent = '已是最新进度。';
      } catch (error) {
        status.textContent = error.name === 'QuotaExceededError' ? '空间不足，仅部分记录可能已导入。' : '导入失败，请检查备份版本和内容。';
      }
    };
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
    const unfinished = posts.find(p => !p.read && p.position > 0 && resume(p));
    if (unfinished) row('next','继续阅读：'+unfinished.title,resume(unfinished),`${Math.round(unfinished.position*100)}%`);
    for (const post of posts.slice(0,12)) {
      row('recent',post.title,resume(post),post.read ? '已读' : post.position ? `续读 ${Math.round(post.position*100)}%` : '访问过');
    }
    const week = [], now = Date.now();
    for (const p of posts) week.push([p.ts, p.title, resume(p)]);
    function articleKey(path) {
      try { return decodeURIComponent(new URL(path, location.origin).pathname).replace(/\/(index\.html)?$/, ''); }
      catch { return null; }
    }
    const read = new Set(posts.filter(p => p.read).map(p => articleKey(p.id)));
    for (const bm of store.list('bookmark')) {
      if (typeof bm.path !== 'string') continue;
      const href = root+bm.path.replace(/^\/+/,'');
      row('bookmarks',bm.title,href);
      if (!read.has(articleKey(href))) row('unread',bm.title,href);
    }
    async function json(path) {
      const response = await fetch(root+path);
      if (!response.ok) throw new Error(path);
      return response.json();
    }
    const coursesData = json('study/courses.json'), labData = json('labs/catalog.json');
    const results = await Promise.allSettled([
      coursesData.then(({courses,spines}) => {
        const visits = new Map(posts.map(p => [p.id,p]));
        if (!unfinished) {
          const current = posts.find(p => p.read);
          const course = current && Object.values(courses).find(c => c.articles.includes(current.id));
          const next = course?.articles.slice(course.articles.indexOf(current.id)+1).find(url => !visits.get(url)?.read);
          if (next) row('next','系列下一篇：'+course.title,next);
        }
        const collections = new Map();
        for (const [id,course] of Object.entries(courses)) {
          const cid = id.split('/')[0];
          if (!collections.has(cid)) collections.set(cid, {title:course.collection, articles:[]});
          collections.get(cid).articles.push(...course.articles);
        }
        for (const [cid,group] of collections) {
          if (!group.articles.some(url => visits.has(url))) continue;
          const done = group.articles.filter(url => visits.get(url)?.read).length;
          if (done < group.articles.length) row('collections',group.title,root+'learning/'+cid+'/',`已读 ${done} / ${group.articles.length}`);
        }
        for (const [id,course] of Object.entries({...spines,...courses})) {
          const seen = course.articles.filter(a => visits.has(a));
          if (!seen.length) continue;
          const count = seen.filter(a => visits.get(a).read).length;
          row(course.url && count === course.articles.length ? 'complete' : 'courses', (course.url ? '' : '主线 · ')+course.title, course.url || root+'learning/'+id+'/',
              `已读 ${count} / ${course.articles.length}`);
        }
        return courses;
      }),
      labData.then(catalog => {
        const labs = new Map(catalog.map(l => [l.id,l]));
        let continued = false, review = false;
        for (const entry of store.list('lab')) {
          const lab = labs.get(entry.id);
          if (!lab) continue;
          const note = (entry.finished ? '已走完' : `第 ${entry.step} / ${entry.total} 步`)+
            (entry.right || entry.wrong ? ` · 答对 ${entry.right||0} 次，答错 ${entry.wrong||0} 次` : ' · 暂无答题记录');
          const href = labLink(lab.url, entry);
          row('labs',lab.title,href,note);
          if (!entry.finished) row('pending',lab.title,href,note);
          week.push([entry.ts, '实验：'+lab.title, href]);
          if (!continued && !entry.finished && entry.step > 1) {
            row('next','继续实验：'+lab.title,href,note);
            continued = true;
          }
          if (!review && entry.answer === false) {
            row('next','复习：'+lab.title,lab.url,lab.question);
            review = true;
          }
          if (entry.answer === false) row('review',lab.title,lab.url,lab.question);
        }
        return catalog;
      })
    ]);
    if (results.some(r => r.status === 'rejected')) status.textContent = '部分目录未加载，请稍后刷新。';
    else backup(results[0].value, results[1].value, status);
    if (!el('study-next').children.length) row('next','从学习目标选择合集',root+'learning/');
    for (const [ts,title,href] of week.sort((a,b) => b[0]-a[0])) {
      if (ts <= now && ts >= now-7*86400000) row('week',title,href,new Date(ts).toLocaleDateString('zh-CN'));
    }
    for (const list of el('study-home').querySelectorAll('details ul')) {
      list.parentNode.querySelector('summary').append(` · ${list.children.length}`);
      if (!list.children.length) list.parentNode.open = false;
    }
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
