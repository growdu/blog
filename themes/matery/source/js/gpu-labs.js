'use strict';
(function () {
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }
  function toolbar(root, labels) {
    const bar = root.querySelector('.gpu-lab-toolbar');
    labels.forEach(([action, text]) => {
      const b = el('button', '', text);
      b.type = 'button';
      b.dataset.action = action;
      bar.appendChild(b);
    });
  }
  function bindCommon(root, obj) {
    root.addEventListener('click', (event) => {
      const button = event.target.closest('button[data-action]');
      if (!button) return;
      const action = button.dataset.action;
      if (obj[action]) obj[action]();
      obj.render();
    });
    root.addEventListener('change', (event) => {
      if (event.target.matches('select')) {
        obj[event.target.dataset.param] = Number(event.target.value);
        if (obj.reset) obj.reset();
        obj.render();
      }
    });
  }
  function control(root, name, label, value, options) {
    const holder = root.querySelector('.gpu-lab-controls');
    holder.appendChild(el('span', 'gpu-lab-control-label', label));
    const select = el('select');
    select.dataset.param = name;
    options.forEach((v) => {
      const opt = el('option', '', String(v));
      opt.value = String(v);
      if (String(v) === String(value)) opt.selected = true;
      select.appendChild(opt);
    });
    holder.appendChild(select);
  }
  function status(root, text) { root.querySelector('[data-status]').textContent = text; }

  /* CUDA 线程索引：按 block 步进，展示 global id 与越界路径。 */
  function cudaLab(root) {
    const state = { n: 18, threads: 4, block: -1, timer: null };
    const stage = root.querySelector('.gpu-lab-stage');
    control(root, 'threads', '每 block 线程', 4, [2, 4, 8]);
    control(root, 'n', '数据量 n', 18, [12, 18, 24]);
    toolbar(root, [['step', '单步'], ['start', '启动'], ['pause', '暂停'], ['reset', '重置']]);
    const blocks = () => Math.ceil(state.n / state.threads);
    function cell(t, b) {
      const i = b * state.threads + t;
      const c = el('div', 'cuda-thread', String(i));
      if (i >= state.n) { c.classList.add('invalid'); c.title = '越界，必须被 if (i < n) 保护'; }
      return c;
    }
    const api = {
      start() { this.pause(); state.timer = window.setInterval(() => { api.step(); api.render(); }, 700); },
      pause() { if (state.timer) window.clearInterval(state.timer); state.timer = null; },
      reset() { api.pause(); state.block = -1; },
      step() { const last = blocks() - 1; state.block = state.block >= last ? 0 : state.block + 1; },
      render() {
        stage.innerHTML = '';
        const wrap = el('div', 'cuda-blocks');
        for (let b = 0; b < blocks(); b++) {
          const card = el('div', 'cuda-block' + (b === state.block ? ' active' : ''));
          card.appendChild(el('div', 'cuda-block-title', `blockIdx.x=${b}`));
          const grid = el('div', 'cuda-threads');
          grid.style.gridTemplateColumns = `repeat(${state.threads},1fr)`;
          for (let t = 0; t < state.threads; t++) {
            const c = cell(t, b);
            if (b < state.block || (b === state.block && state.timer)) c.classList.add('done');
            if (b === state.block) c.classList.add('active');
            grid.appendChild(c);
          }
          card.appendChild(grid);
          wrap.appendChild(card);
        }
        stage.appendChild(wrap);
        const red = Math.max(0, blocks() * state.threads - state.n);
        status(root, `第 ${state.block < 0 ? 0 : state.block + 1}/${blocks()} 个 block · globalIdx = blockIdx × ${state.threads} + threadIdx · ${red} 个线程会命中 if (i >= n) 保护`);
        if (state.block >= blocks() - 1 && state.timer) api.pause();
      }
    };
    bindCommon(root, api); api.render();
  }

  /* 矩阵分块：单输出块 × K 分段，观察 A/B 片段复用与累加。 */
  function matmulLab(root) {
    const N = 6;
    const state = { tile: 2, k: -1, timer: null };
    const stage = root.querySelector('.gpu-lab-stage');
    control(root, 'tile', 'tile / BK', 2, [2, 3]);
    toolbar(root, [['step', '单步'], ['start', '启动'], ['pause', '暂停'], ['reset', '重置']]);
    const steps = () => Math.ceil(N / state.tile);
    function matrix(kind) {
      const box = el('div', 'mat-grid');
      box.style.gridTemplateColumns = `repeat(${N + 1},32px)`;
      box.appendChild(el('div', 'mat-head', ''));
      for (let c = 0; c < N; c++) box.appendChild(el('div', 'mat-head', String(c)));
      for (let r = 0; r < N; r++) {
        box.appendChild(el('div', 'mat-head', String(r)));
        for (let c = 0; c < N; c++) {
          const cell = el('div', 'mat-cell', '·');
          cell.dataset.matrix = kind; cell.dataset.r = r; cell.dataset.c = c;
          box.appendChild(cell);
        }
      }
      return box;
    }
    function paint() {
      const from = Math.max(0, state.k) * state.tile, to = Math.min(N, from + state.tile);
      stage.querySelectorAll('.mat-cell').forEach((cell) => {
        const r = Number(cell.dataset.r), c = Number(cell.dataset.c), m = cell.dataset.matrix;
        cell.classList.remove('hit', 'target');
        if (state.k < 0) return;
        if (m === 'A' && r < state.tile && c >= from && c < to) cell.classList.add('hit');
        if (m === 'B' && r >= from && r < to && c < state.tile) cell.classList.add('hit');
        if (m === 'C' && r < state.tile && c < state.tile) {
          cell.textContent = state.k < 0 ? '·' : 'Σ';
          cell.classList.add('target');
        }
      });
    }
    const api = {
      start() { this.pause(); state.timer = window.setInterval(() => { api.step(); api.render(); }, 800); },
      pause() { if (state.timer) window.clearInterval(state.timer); state.timer = null; },
      reset() { api.pause(); state.k = -1; },
      step() { state.k = state.k + 1 >= steps() ? 0 : state.k + 1; },
      render() {
        stage.innerHTML = '';
        const panels = el('div', 'mat-panels');
        [['A', 'A · BM × BK 片段'], ['B', 'B · BK × BN 片段'], ['C', 'C · BM × BN 输出块']].forEach(([m, title]) => {
          const card = el('div');
          card.appendChild(el('p', 'mat-title', title)); card.appendChild(matrix(m));
          panels.appendChild(card);
        });
        stage.appendChild(panels); paint();
        const from = Math.max(0, state.k) * state.tile;
        status(root, `K 分段 ${state.k < 0 ? '-' : state.k + 1}/${steps()}：A[0:${state.tile}, ${from}:${from + state.tile}] 与 B[${from}:${from + state.tile}, 0:${state.tile}] 进共享内存后，分别被 ${N / state.tile} 个对侧 tile 复用`);
        if (state.k >= steps() - 1 && state.timer) api.pause();
      }
    };
    bindCommon(root, api); api.render();
  }

  /* PagedAttention：页表 + 物理页池，手动/自动生成 token。 */
  function pagedLab(root) {
    const state = { pool: 6, pages: [], next: 0, turn: 0, timer: null, log: '点击生成或启动，观察物理页按需分配。' };
    const stage = root.querySelector('.gpu-lab-stage');
    control(root, 'pool', '物理页数', 6, [4, 6, 8]);
    toolbar(root, [['genA', 'A +1 token'], ['genB', 'B +1 token'], ['start', '自动生成'], ['pause', '暂停'], ['reset', '重置']]);
    const pageCount = () => Math.ceil(state.next / 4) || 0;
    function alloc(seq) {
      const physical = state.pages.filter((p) => p && p.seq === seq).length * 4;
      const open = state.pages.find((p) => p && p.seq === seq && p.slots < 4);
      if (open) { open.slots++; state.next++; return; }
      if (pageCount() >= state.pool) { state.log = `页池已满：无法再给 ${seq} 分配物理页，需要释放、抢占或扩容。`; return; }
      const idx = state.pages.findIndex((p) => p === null);
      const page = idx >= 0 ? idx : state.pages.length;
      state.pages[page] = { seq, slots: 1 };
      state.next++;
      state.log = `序列 ${seq} 生成第 ${state.next} 个 token，映射到物理页 ${page}；页表按块记录，不要求连续。`;
    }
    const api = {
      genA() { alloc('A'); }, genB() { alloc('B'); },
      start() { this.pause(); state.timer = window.setInterval(() => { const s = state.turn++ % 2 ? 'B' : 'A'; api['gen' + s](); api.render(); }, 750); },
      pause() { if (state.timer) window.clearInterval(state.timer); state.timer = null; },
      reset() { api.pause(); state.pages = []; state.next = 0; state.turn = 0; state.log = '已重置。'; },
      render() {
        stage.innerHTML = '';
        const table = el('div', 'page-table');
        ['A', 'B'].forEach((seq) => {
          const card = el('div', 'page-table-card');
          card.appendChild(el('div', 'page-table-title', `序列 ${seq} 页表`));
          const list = el('ol', 'page-table-list');
          const owned = state.pages.map((p, i) => p && p.seq === seq ? i : -1).filter((i) => i >= 0);
          if (!owned.length) list.appendChild(el('li', '', '暂无分配'));
          owned.forEach((i) => list.appendChild(el('li', '', `逻辑块 ${owned.indexOf(i)} → 物理页 ${i}`)));
          card.appendChild(list); table.appendChild(card);
        });
        stage.appendChild(table);
        const pool = el('div', 'page-pool');
        for (let i = 0; i < state.pool; i++) {
          const data = state.pages[i];
          const block = el('div', 'page-block' + (data ? '' : ' free'));
          const title = el('div', 'page-title');
          title.appendChild(el('span', '', `物理页 ${i}`));
          title.appendChild(el('span', '', data ? data.seq : '空闲'));
          block.appendChild(title);
          const slots = el('div', 'page-slots');
          for (let s = 0; s < 4; s++) slots.appendChild(el('div', 'page-slot' + (data && s < data.slots ? ' seq-' + data.seq.toLowerCase() : ''), data && s < data.slots ? 'KV' : ''));
          block.appendChild(slots); pool.appendChild(block);
        }
        stage.appendChild(pool);
        status(root, `${state.log} · 已用 ${pageCount()}/${state.pool} 页 · 每页 4 个 token 槽位`);
        if (pageCount() >= state.pool && state.timer) api.pause();
      }
    };
    bindCommon(root, api); api.render();
  }

  document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('[data-gpu-lab]').forEach((root) => {
      const type = root.dataset.gpuLab;
      if (type === 'cuda') cudaLab(root);
      if (type === 'matmul') matmulLab(root);
      if (type === 'paged') pagedLab(root);
    });
  });
})();
