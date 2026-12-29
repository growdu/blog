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

function draw(index){
  pos=Math.max(0,Math.min(index,frames.length-1));
  const f=frames[pos];
  if(pos===frames.length-1) stop();
  el('seek').value=pos;
  el('count').textContent=(pos+1)+' / '+frames.length;
  el('prev').disabled=pos===0;
  el('next').disabled=pos===frames.length-1;
  for(const key of ['state','metric','action','reason']) el(key).textContent=f[key];
  el('diagram').innerHTML=f.graph?graphSVG(f.graph,f.active):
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
  const n=ids.indexOf(id);
  scene=scenes[id];
  buttons('tabs',ids.map((k,i)=>'0'+(i+1)+'　'+scenes[k].name),n,i=>{location.hash=ids[i]});
  el('question').textContent=scene.question;
  el('title').textContent=scene.name;
  el('cost').textContent=scene.cost;
  el('guide').href='../../learning/algorithms/L'+(1+Math.floor(n/2))+'/';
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
