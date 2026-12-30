// Keep the original <code> intact: Prism may still be loading the language.
(() => {
  const article = document.getElementById('articleContent');
  if (!article) return;
  const dialog = document.createElement('dialog');
  dialog.className = 'reader-screen';
  dialog.setAttribute('aria-label', '全屏阅读代码');
  document.body.append(dialog);

  function button(parent, text, action) {
    const b = document.createElement('button');
    b.type = 'button';
    b.textContent = text;
    b.onclick = action;
    parent.append(b);
    return b;
  }
  async function copy(text, container) {
    if (navigator.clipboard?.writeText) return navigator.clipboard.writeText(text);
    const field = document.createElement('textarea');
    field.value = text;
    container.append(field);
    field.select();
    try {
      if (!document.execCommand('copy')) throw new Error('copy unavailable');
    } finally { field.remove(); }
  }
  for (const code of article.querySelectorAll('pre > code')) {
    const pre = code.parentElement;
    if (pre.closest('.mermaid, .code-reader')) continue;
    const text = code.textContent;
    const count = text.replace(/\n$/, '').split('\n').length;
    const area = document.createElement('div');
    area.className = 'code-reader';
    const bar = document.createElement('div');
    bar.className = 'reader-tools';
    const label = document.createElement('span');
    label.textContent = (pre.dataset.language || code.className.match(/language-([\w+-]+)/)?.[1] || 'text') + ' · ' + count + ' 行';
    bar.append(label);
    pre.before(area);
    area.append(bar, pre);
    const copyButton = button(bar,'复制',async () => {
      try { await copy(text, dialog.open ? dialog : document.body); copyButton.textContent = '已复制'; }
      catch { copyButton.textContent = '请手动复制'; }
      setTimeout(() => { copyButton.textContent = '复制'; },1800);
    });
    copyButton.setAttribute('aria-live','polite');
    if (count > 1) {
      const numbers = document.createElement('span');
      numbers.className = 'reader-lines';
      numbers.hidden = true;
      numbers.setAttribute('aria-hidden','true');
      pre.prepend(numbers);
      const toggle = button(bar,'行号',() => {
        if (!numbers.childElementCount) {
          for (let i=1; i<=count; i++) {
            const line = document.createElement('span');
            line.dataset.n = i;
            numbers.append(line);
          }
        }
        numbers.hidden = !numbers.hidden;
        toggle.setAttribute('aria-pressed',String(!numbers.hidden));
        if (numbers.hidden) code.style.removeProperty('--marked-line');
        else if (numbers.querySelector('.marked')) mark(numbers.querySelector('.marked'));
      });
      toggle.title = '显示行号，点击行号高亮关键行';
      toggle.setAttribute('aria-pressed','false');
      function mark(line) {
        code.style.setProperty('--marked-line', Number(line.dataset.n)-1);
      }
      numbers.onclick = e => {
        if (!e.target.dataset.n) return;
        const old = numbers.querySelector('.marked');
        old?.classList.remove('marked');
        if (e.target === old) code.style.removeProperty('--marked-line');
        else { e.target.classList.add('marked'); mark(e.target); }
      };
      if (count > 25) {
        area.classList.add('short-code');
        const expand = button(bar,'展开',() => {
          const short = area.classList.toggle('short-code');
          expand.textContent = short ? '展开' : '收起';
          expand.setAttribute('aria-expanded',String(!short));
          if (short) pre.scrollTop = 0;
        });
        expand.setAttribute('aria-expanded','false');
      }
    }
    const full = button(bar,'全屏',() => {
      if (dialog.open) return dialog.close();
      const marker = document.createElement('div');
      marker.style.height = area.offsetHeight + 'px';
      marker.style.margin = '1em 0';
      area.replaceWith(marker);
      dialog.append(area);
      full.textContent = '退出全屏';
      dialog.onclose = () => {
        marker.replaceWith(area);
        full.textContent = '全屏';
        full.focus({preventScroll:true});
      };
      dialog.showModal();
      full.focus();
    });
  }
})();
