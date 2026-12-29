'use strict';
const $ = id => document.getElementById(id);
const collection = location.protocol==='file:' ? 'https://growdu.cn/learning/logical-replication/' : '../../learning/logical-replication/';
document.querySelector('header a').href=collection;
const modes = Object.keys(lessons);
const nodes = [
  ['发布端','pub','M4 6a8 3 0 1 0 16 0a8 3 0 1 0-16 0M4 6v12a8 3 0 0 0 16 0V6M4 12a8 3 0 0 0 16 0','观察发布端普通查询的结果。事务自己写入的值可能更早可见。'],
  ['解码与槽','buffer','m12 3 10 5-10 5L2 8zM2 12l10 5 10-5M2 16l10 5 10-5','解码器按事务整理 WAL。槽决定从哪里恢复，确认消费和释放旧 WAL 有不同条件。'],
  ['逻辑协议','wire','M2 7h19l-5-5m5 5-5 5M22 17H3l5 5m-5-5 5-5','B / R / I / U / C 分别代表 BEGIN、RELATION、INSERT、UPDATE、COMMIT。COPY 使用单独的初始同步路径。'],
  ['订阅进程','worker','M4 4h16v16H4zM8 9l3 3-3 3M13 15h4','主 apply 负责常规增量。初始同步和大事务可以有其他 worker 参与。'],
  ['订阅端','sub','M3 4h18v16H3zM3 10h18M3 15h18M10 10v10','这里观察另一个会话在新快照下能看到的已提交数据。']
];
let mode, option, frames, index, timer, following = false;
function button(parent, text, handler) {
  const el = document.createElement('button');
  el.textContent = text;
  el.onclick = handler;
  $(parent).append(el);
  return el;
}
modes.forEach((key,i) => {
  const el = button('tabs',lessons[key][0],()=>choose(key,0));
  const num = document.createElement('b');
  num.textContent = String(i+1).padStart(2,'0');
  el.prepend(num);
});
nodes.forEach(([name,key,path,info],i)=>{
  const el = button('nodes',name,()=>{
    pause();
    $('inspect').textContent = name+' · '+frames[index][key]+'　'+info;
  });
  el.insertAdjacentHTML('afterbegin','<svg aria-hidden="true" viewBox="0 0 24 24"><path d="'+path+'"/></svg>');
  el.append(document.createElement('small'));
});
function pause() {
  clearInterval(timer);
  timer = null;
  $('play').textContent = index === frames.length-1 ? '↻ 重播' : '▶ 播放';
}
function play() {
  if(timer) return pause();
  if(index===frames.length-1) seek(0);
  $('play').textContent='Ⅱ 暂停';
  timer = setInterval(()=>seek(index+1,true),3200/parseFloat($('speed').value));
}
const amounts=()=>[Number($('oldAmount').value),Number($('newAmount').value)];
let originLabel='模拟消息';
function inspectRow(raw) {
  const rows=readRow(raw);
  $('fields').replaceChildren();
  $('packetNote').textContent=originLabel+' · '+raw.replace(/^\\x/,'').replace(/\s/g,'').length/2+' 字节 · 点选字段查看解释';
  rows.forEach((field,i)=>{
    const {name,offset,n,value,hex}=field;
    const explain=()=>{
      for(const item of $('fields').children) item.setAttribute('aria-pressed',item===el);
      const hint=name.includes('格式')?'t 表示文本。后面 4 字节按大端顺序记录长度。':
        name.includes('长度')?'只计列值本身的字节。':
        name.includes('OID')?'用先前 RELATION 消息中的 ID 找表，订阅端本地 OID 可以不同。':
        name.includes('标记')?'O 引出完整旧行，N 引出新行。':
        name.includes('amount')||name.includes('id')?'十进制数字按字符编码，一个数字占一个字节。':'';
      $('fieldInfo').textContent='偏移 '+offset+' · '+n+' 字节　'+name+' = '+value+'　'+hint;
    };
    const el=button('fields',name,explain);
    const code=document.createElement('code');
    code.textContent=hex.match(/../g).join(' ');
    el.append(code);
    if(!i) explain();
  });
}
function example() {
  originLabel='模拟消息';
  $('packetError').textContent='';
  const hex=encodeRow(...amounts());
  if(hex) inspectRow(hex);
  else {
    $('fields').replaceChildren();
    $('packetNote').textContent='两个金额都小于 100，pgoutput 没有为这次更新生成行消息。';
    $('fieldInfo').textContent='将更新后金额移到 100，观察第一个字节如何变化。';
  }
}
for(const [key,raw] of Object.entries(captured)) {
  button('samples',key+' · '+raw.length/2+' B',()=>{
    pause();
    originLabel='PG18 实测 '+key+' · 与模拟时间轴独立';
    $('packetError').textContent='';
    $('packetInput').value=raw;
    inspectRow(raw);
  });
}
button('samples','返回模拟',example);
$('restorePacket').onclick=example;
$('parsePacket').onclick=()=>{
  const previous=originLabel;
  try {
    originLabel='本地输入';
    inspectRow($('packetInput').value.trim());
    $('packetError').textContent='';
  } catch(error) {
    originLabel=previous;
    $('packetError').textContent=error.message+'　上方仍为上一次结果。';
  }
};
for(const [key,label] of Object.entries(actions)) {
  button('predict',label,()=>{
    const answer=filterResult(...amounts());
    $('verdict').textContent=(answer.kind===key?'预测正确。':'结果为 '+actions[answer.kind]+'。')+answer.reason;
    seek(4);
    if(matchMedia('(min-width: 990px)').matches) $('verdict').scrollIntoView({block:'nearest'});
  });
}
for(const el of [$('oldAmount'),$('newAmount')]) el.oninput=()=>choose('filter',-1);
const topics=[
  ['入门与解码',[1,2]], ['协议与表结构',[3,6,8]],
  ['同步和回放',[4,5]], ['故障与迁移',[9,10,11]], ['开发与测试',[12,13]]
];
function topicOf(key){
  return String(topics.findIndex(([,ids])=>ids.includes(lessons[key][3])));
}
topics.forEach(([label],i)=>$('topic').add(new Option(label,String(i))));
function filterTabs(){
  const q=$('searchLab').value.trim().toLowerCase();
  let count=0;
  modes.forEach((key,i)=>{
    const [name,question,choices,id]=lessons[key];
    const show=q?[name,question,...choices,key,'L'+id].join(' ').toLowerCase().includes(q)
      :$('topic').value==='all'||topicOf(key)===$('topic').value;
    $('tabs').children[i].hidden=!show;
    if(show)count++;
  });
  $('matches').textContent=count?count+' 个实验':'没有匹配项，请换个关键词';
}
$('topic').onchange=()=>{$('searchLab').value='';filterTabs()};
$('searchLab').oninput=filterTabs;
$('searchLab').onkeydown=e=>{
  if(e.key==='Enter'&&!e.isComposing)$('tabs').querySelector('button:not([hidden])')?.focus();
};
function revealTopic(key){
  if($('searchLab').value||$('topic').value!=='all')$('topic').value=topicOf(key);
  $('searchLab').value='';
  filterTabs();
}
function choose(key,n) {
  if(!mode)$('topic').value=topicOf(key);
  revealTopic(key);
  mode=key;
  option=n;
  $('filterEdit').hidden=key!=='filter';
  $('tableName').textContent=(key==='filter'?'public.lr_orders':'public.orders')+' · 教学模拟';
  if(key==='filter'){
    if(n>=0) [$('oldAmount').value,$('newAmount').value]=filterCases[n];
    $('oldValue').value=$('oldAmount').value;
    $('newValue').value=$('newAmount').value;
    $('verdict').textContent='';
    example();
  }
  $('ack').value=768;
  const tune=key==='toast'?[2100,18000,100,6000]:key==='memory'?[96,352,16,192]:key==='flush'?[256,768,1,512]:null;
  $('tuning').hidden=!tune;
  if(tune){
    const [min,max,step,value]=tune;
    Object.assign($('setting'),{min,max,step,value});
    $('settingName').textContent=key==='toast'?'外部值字节数':key==='memory'?'解码内存阈值':'本地刷盘位置';
  }
  frames=simulate(mode,n,amounts());
  const [,question,choices,series]=lessons[mode];
  $('question').textContent=question;
  Array.from($('tabs').children).forEach((el,i)=>el.setAttribute('aria-pressed',modes[i]===mode));
  $('options').replaceChildren();
  choices.forEach((text,i)=>{
    const el=button('options',text,()=>{choose(mode,i);$('options').children[i].focus()});
    el.setAttribute('aria-pressed',i===n);
  });
  renderSteps();
  $('read').href=collection+'L'+series+'/';
  $('read').textContent='阅读 L'+series+' · 对应系列 →';
  $('advance').textContent=mode===modes.at(-1)?'回到实验一 ↺':'下一个实验 →';
  if(location.hash.slice(1)!==key) location.hash=key;
  seek(0);
}
function renderSteps(){
  $('steps').replaceChildren();
  frames.forEach((f,i)=>{
    const el=button('steps',(i+1)+' '+f.stage,()=>seek(i));
    el.title=f.title;
  });
  $('seek').max=frames.length-1;
}
$('setting').oninput=()=>{
  const old=frames[index],last=index===frames.length-1;
  frames=simulate(mode,option,amounts(),768,Number($('setting').value));
  renderSteps();
  const same=frames.findIndex(f=>f.stage===old.stage && f.title===old.title);
  seek(last?frames.length-1:same>=0?same:index);
};
function decide(n){
  choose('prepared',n);
  seek(frames.length-1);
  $('options').children[n].focus();
}
$('commitDecision').onclick=()=>decide(1);
$('abortDecision').onclick=()=>decide(2);
function drawWorkshop(f){
  $('decide').hidden=mode!=='prepared'||f.stage!=='准备';
  const box=$('diagram');
  box.replaceChildren();
  const hex=n=>'0/'+n.toString(16).toUpperCase();
  if(mode==='toast') $('amountNow').value=$('setting').value+' B';
  if(f.meter){
    const {used,limit}=f.meter;
    $('amountNow').value=limit+' KiB';
    const bar=document.createElement('progress');
    bar.max=limit;
    bar.value=used;
    bar.setAttribute('aria-label','内存使用量');
    bar.classList.toggle('full',used>=limit);
    box.append(bar,used+' / '+limit+' KiB · '+(used>=limit?'触发溢写':'剩余 '+(limit-used)+' KiB'));
  }else if(f.mapping){
    const {local,pairs,covered}=f.mapping;
    $('amountNow').value=hex(local);
    box.append('掉电前 · 本地提交 → 远端结束位置');
    pairs.forEach(([l,r],i)=>{
      const line=document.createElement('div');
      line.className=i<covered?'safe':'pending';
      line.textContent='ABC'[i]+'　'+hex(l)+' → '+hex(r)+'　'+(i<covered?'已覆盖':'待刷盘');
      box.append(line);
    });
  }
  $('setting').setAttribute('aria-valuetext',$('amountNow').value);
}
function showLines(el,line,radius) {
  el.replaceChildren();
  pgSource.snippets[line].lines.forEach((value,i)=>{
    if(Math.abs(i-5)>radius) return;
    const row=document.createElement('span'), number=document.createElement('i');
    if(i===5) row.className='hot';
    number.textContent=line+i-5;
    row.append(number, document.createTextNode(value));
    el.append(row);
  });
  el.scrollLeft=0;
}
$('ack').oninput=()=>{
  frames=simulate(mode,option,amounts(),Number($('ack').value));
  seek(frames.length-1);
};
function seek(target,auto=false) {
  const previousIndex=index;
  index=Math.min(frames.length-1,Math.max(0,target));
  const f=frames[index], prev=frames[index-1], src=pgSource.snippets[f.line];
  const end=index===frames.length-1;
  $('packetView').hidden=mode!=='filter' || index<4;
  if(!auto || end) pause();
  $('seek').value=index;
  $('count').textContent=(index+1)+' / '+frames.length;
  $('prev').disabled=$('back').disabled=!index;
  $('next').disabled=$('forward').disabled=end;
  Array.from($('steps').children).forEach((el,i)=>el.setAttribute('aria-current',i===index?'step':'false'));
  const current=$('steps').children[index];
  if ($('steps').scrollWidth > $('steps').clientWidth) {
    $('steps').scrollLeft=current.offsetLeft-$('steps').children[0].offsetLeft-60;
  }
  nodes.forEach(([name,key],i)=>{
    const el=$('nodes').children[i];
    el.classList.toggle('active',f.node===i);
    el.lastChild.textContent=f[key];
  });
  // Highlight the direction of the event, including feedback flowing backwards.
  const strip=$('nodes');
  strip.querySelector('.packet')?.remove();
  if (prev && previousIndex===index-1 && prev.node!==f.node &&
      !matchMedia('(prefers-reduced-motion: reduce)').matches) {
    const packet=document.createElement('span');
    packet.className='packet';
    strip.append(packet);
    const point=i=>{
      const box=strip.children[i].getBoundingClientRect();
      const board=strip.getBoundingClientRect();
      return {left:box.left-board.left+box.width/2+'px',top:box.top-board.top+box.height/2+'px'};
    };
    const motion=packet.animate([point(prev.node),point(f.node)],{duration:480,easing:'ease-in-out'});
    motion.onfinish=()=>packet.remove();
  }
  for (const key of ['pub','sub']) {
    const el=$(key);
    el.textContent=f[key];
    el.classList.toggle('change',!!prev && prev[key]!==f[key]);
  }
  $('measure').textContent=mode==='schema'?'orders · 表结构':['decode','conflict'].includes(mode)?'金额 · 订单 1 / 订单 2':'金额 · 订单 1';
  const changes=[];
  for(const [key,label] of [['pub','发布'],['sub','订阅']]) {
    if(prev && prev[key]!==f[key]) changes.push(label+' '+prev[key]+' → '+f[key]);
  }
  $('delta').textContent=changes.join(' · ') || (f.pub===f.sub?'当前读数相同':'两端读数不同');
  $('inspect').textContent='槽 · '+f.slot+'　/　点击链路节点查看说明';
  $('chain').hidden=!!f.lanes;
  $('boardTitle').textContent=f.lanes?lessons[mode][0]:'复制链路';
  if(f.lanes){
    $('tableName').textContent='PG18 · 教学模拟';
    $('inspect').textContent='高亮表示与上一步相比发生变化的值。点右侧函数名查看源码。';
  }
  drawWorkshop(f);
  $('wireLab').hidden=!f.raw;
  if(f.raw) loadWire(f.raw);
  $('lanes').replaceChildren();
  f.lanes?.forEach(([label,value],i)=>{
    const row=document.createElement('div'),cell=document.createElement('b');
    cell.textContent=value;
    if(prev && prev.lanes[i][1]!==value) row.className='changed';
    row.append(label,cell);
    $('lanes').append(row);
  });
  $('ackEdit').hidden=mode!=='slot'||option!==0||!end;
  $('ackValue').value='0/'+Number($('ack').value).toString(16).toUpperCase();
  $('lsn').replaceChildren();
  if(f.positions) {
    $('inspect').textContent='末端距重启点 '+(f.positions[2]-f.positions[0])+' 字节 · 文件回收还受其他槽和检查点等影响。';
    ['restart_lsn','confirmed_flush_lsn','示例 WAL 末端'].forEach((key,i)=>{
      const row=document.createElement('div'),bar=document.createElement('progress');
      bar.max=f.positions[2];
      bar.value=f.positions[i];
      bar.setAttribute('aria-label',key);
      row.append(key,bar,'0/'+bar.value.toString(16).toUpperCase());
      $('lsn').append(row);
    });
  }
  $('actor').textContent=nodes[f.node][0]+'  /  '+f.stage;
  $('title').textContent=f.title;
  $('text').textContent=f.text;
  $('code').textContent=src.fn+'()';
  $('path').textContent=src.path+' · L'+f.line;
  $('upstream').href='https://github.com/postgres/postgres/blob/'+pgSource.rev+'/'+src.path+'#L'+f.line;
  showLines($('snippet'),f.line,2);
  if(following) renderDialog();
}
function renderDialog() {
  $('lines').hidden=$('back').hidden=$('forward').hidden=!following;
  if(following){
    $('dialogTitle').textContent=$('code').textContent;
    $('dialogText').textContent=$('path').textContent+'\n'+frames[index].title;
    showLines($('lines'),frames[index].line,5);
  } else {
    $('dialogTitle').textContent='如何观察一次复制';
    $('dialogText').textContent='先选择场景和条件，再按空格播放。用 ← → 单步，Home 回到起点，拖动时间轴或点击步骤跳转。切换条件会从头开始。\n\n点击流程节点暂停并查看职责。按 C 打开源码，窗口中的上一步和下一步会跟随实验切换函数。Esc 关闭。\n\n本页基于 PostgreSQL 18 源码制作，使用固定示例，无需连接数据库。金额、事务代号、位置与时间间隔为教学数据。每一步只展示关注的事件，实际进程可并发运行。\n\n源码摘自 PostgreSQL 工程 fc1dbe144d2，行号对应这一提交。完整版权声明随 source.js 提供。';
  }
}
function openDialog(code) {
  pause();
  following=code;
  renderDialog();
  $('detail').showModal();
}
$('detail').onclose=()=>{following=false};
$('code').onclick=()=>openDialog(true);
$('help').onclick=()=>openDialog(false);
$('play').onclick=play;
$('speed').onchange=()=>{if(timer){pause();play()}};
$('reset').onclick=()=>seek(0);
$('prev').onclick=$('back').onclick=()=>seek(index-1);
$('next').onclick=$('forward').onclick=()=>seek(index+1);
$('seek').oninput=e=>seek(Number(e.target.value));
$('advance').onclick=()=>{
  choose(modes[(modes.indexOf(mode)+1)%modes.length],0);
  $('tabs').querySelector('[aria-pressed=true]').scrollIntoView({block:'nearest',inline:'nearest'});
  window.scrollTo(0,0);
};
$('full').hidden=!document.fullscreenEnabled;
$('full').onclick=()=>document.fullscreenElement?document.exitFullscreen():document.documentElement.requestFullscreen();
document.onfullscreenchange=()=>{$('full').textContent=document.fullscreenElement?'退出全屏':'全屏'};
document.onkeydown=e=>{
  if(e.altKey||e.ctrlKey||e.metaKey||e.target.matches('input,select,textarea,summary')||($('detail').open&&!following))return;
  if(e.key==='ArrowLeft')seek(index-1);
  else if(e.key==='ArrowRight')seek(index+1);
  else if(e.key==='Home')seek(0);
  else if(e.key===' '&&!following&&!e.target.matches('button')) play();
  else if(e.key.toLowerCase()==='c'&&!following) openDialog(true);
  else return;
  e.preventDefault();
};
function loadWire(raw){
  $('hexWire').value=raw;
  $('inStream').checked=$('inParallel').checked=false;
  showWire();
}
function showWire(){
  $('wireList').replaceChildren();
  try{
    const {type,fields}=parsePayload($('hexWire').value,$('inStream').checked,$('inParallel').checked);
    $('wireStatus').textContent=type+' · 偏移 / 字节数 / 字段 / 值（仅下表随输入改变）';
    for(const f of fields){
      const row=document.createElement('div');
      row.textContent=[f.offset,f.n,f.name,f.value.slice(0,70)+(f.value.length>70?'…':'')].join('　');
      row.title=f.hex.slice(0,140);
      $('wireList').append(row);
    }
  }catch(e){$('wireStatus').textContent=e.message}
}
$('decodeWire').onclick=()=>{pause();showWire()};
$('hexWire').onfocus=pause;
$('resetWire').onclick=()=>loadWire(frames[index].raw);
function route(){
  const key=location.hash.slice(1);
  if(mode!==key) choose(modes.includes(key)?key:'update',0);
}
window.addEventListener('hashchange',route);
route();
