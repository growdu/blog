'use strict';
// Each model emits a trace of labelled values. Capture strings at emission so later
// mutations (for example a bucket being emptied) never rewrite earlier steps.
function runScenario(scene, branch, value = scene.control?.initial) {
  const frames = [];
  function step(line, action, reason, state) {
    const rows = Object.entries(state).map(([name, v]) => [name, String(v)]);
    frames.push({line, action, reason, rows});
  }
  const correct = scene.run(branch, value, step);
  return {frames, quiz:[scene.predict, scene.answers, correct, scene.hint]};
}
if (typeof module !== 'undefined') module.exports = runScenario;

function mountSystemsLab(collection, scenes) {
  const get = id => document.getElementById(id);
  document.querySelector('main').innerHTML = `
    <div class="finder">
      <select id="topic" aria-label="按系列筛选"><option value="all">全部系列</option></select>
      <input type="search" id="searchLab" aria-label="搜索实验" placeholder="搜索问题、条件或系列编号">
      <span id="matches" role="status"></span>
    </div>
    <nav id="tabs" aria-label="实验场景"></nav>
    <section id="scenario"><h2 id="question"></h2><div id="options" role="group" aria-label="实验条件"></div></section>
    <div id="parameter" class="panel" hidden><label for="setting" id="label"></label> <output id="value" for="setting"></output>
      <input id="setting" type="range"></div>
    <section class="panel" id="transport">
      <div class="row">
        <button id="reset">重置</button><button id="prev">← 上一步</button>
        <button id="play">▶ 播放</button><button id="next">下一步 →</button>
        <select id="speed" aria-label="播放速度"><option>0.5×</option><option selected>1×</option><option>2×</option><option>4×</option></select>
        <output id="count" for="seek"></output>
      </div>
      <input id="seek" type="range" min="0" value="0" aria-label="跳转步骤">
    </section>
    <div class="layout">
      <section class="panel">
        <div class="row"><h3 id="title"></h3><small>教学模型 · 未连接实例</small></div>
        <table id="diagram" aria-label="当前状态与上一步的对照">
          <thead><tr><th>观察项</th><th>上一步</th><th>当前值</th></tr></thead><tbody></tbody>
        </table>
        <article aria-live="polite"><h3 id="action"></h3><p id="reason"></p></article>
      </section>
      <aside class="panel">
        <h3>先猜一猜</h3><p id="quiz"></p><div id="choices"></div><p id="answer" role="status"></p>
        <h3>对照伪代码</h3><pre id="pseudo"></pre><a id="guide"></a>
      </aside>
    </div>
    <footer><b>模型边界</b><span id="boundary"></span></footer>
    <dialog><h2>操作说明</h2><p>先猜结果，再选条件单步验证。带星号的数值与上一步不同。调整滑块会重新计算，保留当前步骤或终点；重置恢复本分支默认参数。</p>
    <p>← → 单步移动，空格播放或暂停，Home 回到开头。地址可分享当前实验，不包含分支和参数。</p><form method="dialog"><button>关闭</button></form></dialog>`;
  const keys = Object.keys(scenes);
  const topic = get('topic');
  for (const sid of new Set(Object.values(scenes).map(s => s.series))) topic.add(new Option(sid, sid));
  const filter = Lab.finder(keys, key => {
    const s = scenes[key];
    return [s.name, s.question, s.series, ...s.options];
  }, key => topic.value === 'all' || scenes[key].series === topic.value);
  topic.onchange = () => { get('searchLab').value = ''; filter(); };
  let active, branch, frames;
  const {seek, pause} = Lab.player({length:()=>frames.length, draw, reset:()=>start(branch)});
  function draw(index) {
    const f = frames[index];
    const previous = new Map(frames[index-1]?.rows);
    get('diagram').tBodies[0].replaceChildren(...f.rows.map(([name, current]) => {
      const row = document.createElement('tr');
      const old = previous.get(name);
      const label = document.createElement('th');
      label.scope = 'row';
      label.textContent = name;
      row.append(label);
      row.insertCell().textContent = old ?? '—';
      const cell = row.insertCell();
      cell.textContent = current;
      if (old !== undefined && current !== old) {
        cell.className = 'updated';
        cell.prepend('＊ ');
      }
      return row;
    }));
    get('action').textContent = `${index+1}. ${f.action}`;
    get('reason').textContent = f.reason;
    Lab.code(active.code, f.line);
  }
  function compute(keepPosition) {
    const old = Number(get('seek').value);
    const last = keepPosition && old === frames.length-1;
    const value = Number(get('setting').value);
    get('value').textContent = value;
    const result = runScenario(active, branch, value);
    frames = result.frames;
    Lab.quiz(result.quiz);
    seek(last ? frames.length-1 : keepPosition ? old : 0);
  }
  function start(i) {
    branch = i;
    if (active.control) {
      const {min,max,initial,step=1,label} = active.control;
      Object.assign(get('setting'),{min,max,step,value:initial});
      get('label').textContent = label;
    }
    compute(false);
  }
  get('setting').oninput = () => compute(true);
  get('help').onclick = () => { pause(); document.querySelector('dialog').showModal(); };
  Lab.buttons('tabs',keys.map(k=>scenes[k].name),-1,i=>{
    if (location.hash === '#'+keys[i]) select(keys[i]);
    else { pause(); location.hash = keys[i]; }
  });
  function select(key) {
    active = scenes[key];
    if (topic.value !== 'all') topic.value = active.series;
    get('searchLab').value = '';
    filter();
    Array.from(get('tabs').children).forEach((b,i)=>b.setAttribute('aria-pressed',keys[i]===key));
    get('question').textContent = active.question;
    get('title').textContent = active.series+' · '+active.name;
    get('boundary').textContent = active.boundary;
    get('parameter').hidden = !active.control;
    Lab.guide(get('guide'),collection+'/'+active.series,key);
    Lab.buttons('options',active.options,0,start);
    start(0);
  }
  Lab.route(keys, select);
}
