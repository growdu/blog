'use strict';
// One player per standalone document. Domain models own their snapshots.
const Lab = (() => {
  const get = id => document.getElementById(id);
  if (window !== window.top && new URLSearchParams(location.search).get('embed') === '1') {
    document.documentElement.classList.add('embedded');
  }

  let scene, initializing = false, restoring = false;
  const controls = ['setting','ack','oldAmount','newAmount'];
  function snapshot() {
    const branch = Array.from(get('options').children).findIndex(b => b.getAttribute('aria-pressed') === 'true');
    const values = {};
    for (const id of controls) {
      const input = get(id);
      if (input && !input.closest('[hidden]')) values[id] = Number(input.value);
    }
    return {branch, values};
  }
  function record(change) {
    if (!scene || restoring) return;
    if (initializing && change.step) {
      initializing = false; // first paint is not a learner action
      return;
    }
    if (change.step) get('lab-resume')?.remove();
    window.StudyProgress?.save('lab', scene, change);
  }
  function answer(correct) {
    const slider = get('seek');
    record({answer:correct, step:Number(slider.value)+1, total:Number(slider.max)+1, ...snapshot()});
  }

  function player({length, draw, delay = 2400, reset, followCode, openCode}) {
    let position = 0, timer = null;
    function pause() {
      clearInterval(timer);
      timer = null;
      get('play').textContent = position === length()-1 ? '↻ 重播' : '▶ 播放';
    }
    function seek(target, auto = false) {
      const last = length()-1;
      const old = position;
      position = Math.min(last, Math.max(0, target));
      if (!auto || position === last) pause();
      get('seek').max = last;
      get('seek').value = position;
      get('count').textContent = `${position+1} / ${last+1}`;
      get('prev').disabled = position === 0;
      get('next').disabled = position === last;
      draw(position, old);
      record({step:position+1, total:last+1, ...snapshot()});
    }
    function play() {
      if (timer !== null) return pause();
      if (position === length()-1) seek(0);
      get('play').textContent = 'Ⅱ 暂停';
      timer = setInterval(() => seek(position+1, true), delay / parseFloat(get('speed').value));
    }
    get('prev').onclick = () => seek(position-1);
    get('next').onclick = () => seek(position+1);
    get('reset').onclick = reset || (() => seek(0));
    get('play').onclick = play;
    get('seek').oninput = e => seek(Number(e.target.value));
    get('speed').onchange = () => { if (timer !== null) { pause(); play(); } };
    get('full').hidden = !document.fullscreenEnabled;
    get('full').onclick = () => document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen();
    document.onfullscreenchange = () => { get('full').textContent = document.fullscreenElement ? '退出全屏' : '全屏'; };
    document.addEventListener('keydown', e => {
      const following = followCode?.();
      if (e.altKey || e.ctrlKey || e.metaKey || e.isComposing ||
          e.target.closest?.('input,select,textarea,summary,[contenteditable]') ||
          (document.querySelector('dialog[open]') && !following)) return;
      if (e.key === 'ArrowLeft') seek(position-1);
      else if (e.key === 'ArrowRight') seek(position+1);
      else if (e.key === 'Home') seek(0);
      else if (e.key === ' ' && !following && !e.target.closest?.('button,a')) play();
      else if (e.key.toLowerCase() === 'c' && openCode && !following) openCode();
      else return;
      e.preventDefault();
    });
    return {seek, pause};
  }

  function buttons(id, labels, selected, choose) {
    const group = get(id);
    group.replaceChildren(...labels.map((label, i) => {
      const b = document.createElement('button');
      b.textContent = label;
      b.setAttribute('aria-pressed', i === selected);
      b.onclick = () => {
        for (const item of group.children) item.setAttribute('aria-pressed', item === b);
        choose(i);
      };
      return b;
    }));
  }
  function quiz([question, choices, correct, hint]) {
    if (document.documentElement.classList.contains('embedded') && !get('prediction') && !get('update-quiz')) {
      const prediction = document.createElement('section');
      prediction.id = 'prediction';
      prediction.className = 'panel';
      prediction.append(get('quiz').previousElementSibling, get('quiz'), get('choices'), get('answer'));
      get('scenario').after(prediction);
    }
    get('quiz').textContent = question;
    get('answer').textContent = '';
    buttons('choices', choices, -1, i => {
      answer(choices[i] === correct);
      get('answer').textContent = (choices[i] === correct ? '答对了！' : `当前条件下应选「${correct}」。`) + hint;
    });
  }
  function code(lines, current) {
    get('pseudo').replaceChildren(...lines.map((line, i) => {
      const span = document.createElement('span');
      span.textContent = line;
      if (i === current) { span.className = 'current'; span.setAttribute('aria-current','step'); }
      return span;
    }));
  }
  function finder(keys, keywords, visible) {
    const search = get('searchLab');
    function filter() {
      const q = search.value.trim().toLowerCase();
      let count = 0;
      keys.forEach((key, i) => {
        const show = q ? [key, ...keywords(key)].join(' ').toLowerCase().includes(q) : visible(key);
        get('tabs').children[i].hidden = !show;
        if (show) count++;
      });
      get('matches').textContent = count ? `${count} 个实验` : '没有匹配项，请换个关键词';
    }
    search.oninput = filter;
    search.onkeydown = e => {
      if (e.key === 'Enter' && !e.isComposing) get('tabs').querySelector('button:not([hidden])')?.focus();
    };
    return filter;
  }
  function route(keys, select) {
    function load() {
      const key = location.hash.slice(1);
      select(keys.includes(key) ? key : keys[0]);
    }
    window.addEventListener('hashchange', load);
    load();
    if (new URLSearchParams(location.search).get('resume') === '1') get('lab-continue')?.click();
  }
  function offerResume() {
    get('lab-resume')?.remove();
    const saved = window.StudyProgress?.read('lab', scene);
    if (!saved?.step || saved.finished) return;
    const row = document.createElement('div');
    row.id = 'lab-resume';
    row.className = 'row panel';
    const resume = document.createElement('button');
    resume.id = 'lab-continue';
    resume.textContent = `继续上次 · 第 ${saved.step} / ${saved.total} 步`;
    resume.onclick = () => {
      restoring = true;
      try { restore(saved); } finally { restoring = false; }
      row.remove();
    };
    const restart = document.createElement('button');
    restart.textContent = '重新开始';
    restart.onclick = () => get('reset').click();
    row.append(resume, restart);
    get('scenario').before(row);
  }
  function restore(saved) {
    if (saved.branch > 0) get('options').children[saved.branch]?.click();
    for (const id of controls) {
      const input = get(id), value = saved.values?.[id];
      if (!input || !Number.isFinite(value) || input.closest('[hidden]') || Number(input.value) === value) continue;
      input.value = value;
      input.dispatchEvent(new Event('input'));
    }
    const slider = get('seek');
    if (saved.total === Number(slider.max)+1) {
      slider.value = saved.step-1;
      slider.dispatchEvent(new Event('input'));
    }
  }
  // The series link also works offline. Load article links once per lab page.
  let catalog;
  async function articleLink(link, ref, destination) {
    document.querySelector('.lab-article')?.remove();
    if (location.protocol === 'file:' || typeof fetch !== 'function') return;
    try {
      catalog ??= fetch('../catalog.json').then(response => response.json());
      const articles = (await catalog).find(lab => lab.id === ref)?.articles;
      if (scene !== ref || !articles?.length || document.querySelector('.lab-article')) return;
      const source = articles.find(a => a.group === destination) || articles[0];
      const url = new URL(source.url, location.origin);
      if (url.origin !== location.origin || url.protocol !== location.protocol) return;
      const anchor = document.createElement('a');
      anchor.className = 'lab-article';
      anchor.href = url.href;
      anchor.textContent = '原文：' + source.title;
      link.after(anchor);
    } catch (_) { /* Unavailable or outdated catalog: keep the series link. */ }
  }
  // Only registered secondary origins may override a scene's default reading link.
  function guide(link, owner, key, alternatives = {}) {
    const next = owner.split('/')[0]+'.'+key;
    if (scene !== next) {
      scene = next;
      initializing = true;
      offerResume();
    }
    const from = new URLSearchParams(location.search).get('from');
    const destination = alternatives[key]?.includes(from) ? from : owner;
    const prefix = location.protocol === 'file:' ? 'https://growdu.cn/' : '../../';
    link.href = `${prefix}learning/${destination}/`;
    link.textContent = `阅读 ${destination.split('/')[1]} · 对应系列 →`;
    articleLink(link, scene, destination);
  }
  return {player, answer, buttons, quiz, code, finder, route, guide};
})();
