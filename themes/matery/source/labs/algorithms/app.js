'use strict';
const el = id => document.getElementById(id);
const ids = Object.keys(scenes);
let frames, pos, timer, scene;

function buttons(id, labels, selected, choose) {
  const group = el(id);
  group.replaceChildren();
  labels.forEach((label,i)=>{
    const b=document.createElement('button');
    b.textContent=label;
    b.setAttribute('aria-pressed',i===selected);
    b.onclick=()=>{
      Array.from(group.children).forEach(item=>item.setAttribute('aria-pressed',item===b));
      choose(i);
    };
    group.append(b);
  });
}

function graphSVG({edges,seen,path},active){
  const coords={A:[36,95],B:[162,32],C:[162,158],D:[310,32],E:[310,158],F:[436,95]};
  const lines=edges.map(([u,v])=>{
    const [x,y]=coords[u], [a,b]=coords[v];
    const route=path.join('');
    const onPath=route.includes(u+v)||route.includes(v+u);
    return `<line class="${onPath?'path':''}" x1="${x}" y1="${y}" x2="${a}" y2="${b}"/>`;
  });
  const nodes=Object.entries(coords).map(([v,[x,y]])=>
    `<circle class="${active.includes(v)?'active':seen.includes(v)?'done':''}" cx="${x}" cy="${y}" r="23"/><text x="${x}" y="${y+6}">${v}</text>`);
  return `<svg viewBox="0 0 472 190" role="img" aria-label="连线 ${edges.join('、')}">${[...lines,...nodes].join('')}</svg>`;
}

function engineeringSVG(g){
  const svg=(body,height)=>`<svg class="engineering" viewBox="0 0 480 ${height}" role="img" aria-label="${scene.name}步骤图">${body}</svg>`;
  const textAt=(x,y,t)=>`<text x="${x}" y="${y+6}">${t}</text>`;
  if(g.kind==='jobs'){
    const scale=Array.from({length:7},(_,i)=>textAt(30+70*i,16,i+'h')).join('');
    return svg(scale+g.jobs.map(([a,b,v],i)=>{
      const y=36+i*48;
      return `<rect x="${30+a*70}" y="${y}" rx="7" width="${(b-a)*70}" height="36" class="${g.chosen.includes(i)?'done':''} ${g.focus===i?'focus':''}"/>`+
        textAt(30+(a+b)*35,y+18,'ABCD'[i]+' · '+v);
    }).join(''),235);
  }
  const byId=new Map(g.nodes.map(n=>[n[0],n]));
  const lines=g.edges.map(([u,v,type,label])=>{
    let [,x,y]=byId.get(u),[,a,b]=byId.get(v);
    let arrow='';
    if(g.kind==='directed'||type==='right'){
      const angle=Math.atan2(b-y,a-x);
      const offset=type==='right'?63:32;
      const side=g.kind==='directed'&&g.edges.some(([s,t])=>s===v&&t===u)?8:0;
      x-=side*Math.sin(angle);y+=side*Math.cos(angle);
      a-=offset*Math.cos(angle)+side*Math.sin(angle);
      b-=offset*Math.sin(angle)-side*Math.cos(angle);
      arrow='marker-end="url(#tip)"';
    }
    return `<line x1="${x}" y1="${y}" x2="${a}" y2="${b}" class="${type||''}" ${arrow}/>`+
      (label?textAt((x+a)/2,y-20,label):'');
  }).join('');
  const shapes=g.nodes.map(([id,x,y,label,color])=>{
    const cls=(color||'')+(id===g.focus?' focus':'');
    const w=g.kind==='pages'?(id==='root'?224:120):g.kind==='skip'?52:0;
    return (w?`<rect x="${x-w/2}" y="${y-17}" rx="6" width="${w}" height="34" class="${cls}"/>`:
      `<circle cx="${x}" cy="${y}" r="${g.kind==='directed'?29:24}" class="${cls}"/>`)+textAt(x,y,label);
  }).join('');
  return svg('<defs><marker id="tip" markerWidth="5" markerHeight="5" refX="4" refY="2.5" orient="auto"><path d="M0 0 L5 2.5 L0 5Z" fill="#8bc6ff"/></marker></defs>'+lines+shapes,
    Math.max(...g.nodes.map(n=>n[2]))+36);
}

function draw(index){
  pos=Math.max(0,Math.min(index,frames.length-1));
  const f=frames[pos];
  if(pos===frames.length-1) stop();
  el('seek').value=pos;
  el('count').textContent=(pos+1)+' / '+frames.length;
  el('prev').disabled=pos===0;
  el('next').disabled=pos===frames.length-1;
  for(const key of ['state','metric','action','reason']) el(key).textContent=f[key];
  el('diagram').innerHTML=f.graph?.kind?engineeringSVG(f.graph):f.graph?graphSVG(f.graph,f.active):
    '<div class="cells">'+f.a.map((v,i)=>
      `<div class="cell ${v===null?'empty':''} ${f.active.includes(i)?'active':f.marks[i]||''}">
       <strong>${v??'·'}</strong><small>[${i}]</small></div>`).join('')+'</div>';
  el('pseudo').replaceChildren(...scene.code.map((line,i)=>{
    const span=document.createElement('span');
    span.textContent=line;
    if(i===f.line) span.className='current';
    return span;
  }));
}
function stop(){
  clearInterval(timer);
  timer=null;
  el('play').textContent='▶ 播放';
}
function play(){
  stop();
  if(pos===frames.length-1) draw(0);
  el('play').textContent='Ⅱ 暂停';
  timer=setInterval(()=>draw(pos+1),1750/parseFloat(el('speed').value));
}
function jump(i){stop();draw(i)}
function loadScene(){
  const key=location.hash.slice(1);
  const id=ids.includes(key)?key:ids[0];
  const groups=[
    ['线性结构','array','order'],['排序与查找','sort','binary'],['哈希与图','hash','bfs','dfs'],
    ['树与跳表','bst','btree','rbtree','skiplist'],['调度与窗口','greedy','dp','window'],
    ['排序对比','bubble','selection','quick','merge','heap']
  ];
  const n=groups.findIndex(group=>group.includes(id));
  const tabs=groups[n].slice(1);
  scene=scenes[id];
  buttons('series',groups.map(([label],i)=>'0'+(i+1)+'　'+label),n,i=>{location.hash=groups[i][1]});
  buttons('tabs',tabs.map(k=>scenes[k].name),tabs.indexOf(id),i=>{location.hash=tabs[i]});
  el('question').textContent=scene.question;
  el('title').textContent=scene.name;
  el('cost').textContent=scene.cost;
  el('guide').href='../../learning/algorithms/L'+(1+n)+'/';
  function start(i){
    const result=simulate(id,i);
    frames=result.frames;
    el('seek').max=frames.length-1;
    const [question,choices,correct,hint]=result.quiz;
    el('quiz').textContent=question;
    el('answer').textContent='';
    buttons('choices',choices,-1,j=>{
      el('answer').textContent=(choices[j]===correct?'答对了！':'再想想。')+hint;
    });
    jump(0);
  }
  buttons('options',scene.options,0,start);
  start(0);
}
el('prev').onclick=()=>jump(pos-1);
el('next').onclick=()=>jump(pos+1);
el('reset').onclick=()=>el('options').querySelector('[aria-pressed=true]').click();
el('seek').oninput=e=>jump(Number(e.target.value));
el('speed').onchange=()=>{if(timer)play()};
el('play').onclick=()=>timer?stop():play();
el('help').onclick=()=>{stop();document.querySelector('dialog').showModal()};
el('full').hidden=!document.fullscreenEnabled;
el('full').onclick=()=>document.fullscreenElement?document.exitFullscreen():document.documentElement.requestFullscreen();
document.onfullscreenchange=()=>{el('full').textContent=document.fullscreenElement?'退出全屏':'全屏'};
document.addEventListener('keydown',e=>{
  if(e.altKey||e.metaKey||e.ctrlKey||document.querySelector('dialog[open]')||e.target.matches('input,select'))return;
  if(e.key==='ArrowLeft')jump(pos-1);
  else if(e.key==='ArrowRight')jump(pos+1);
  else if(e.key==='Home')jump(0);
  else if(e.key===' '&&!e.target.matches('button,a'))el('play').click();
  else return;
  e.preventDefault();
});
window.addEventListener('hashchange',loadScene);
loadScene();
