const fs=require('fs'),assert=require('assert'),Hexo=require('hexo'),{JSDOM}=require('jsdom');
(async()=>{
const dir=process.cwd()+'/themes/matery/source/labs/logical-replication/',path=dir+'index.html';
const h=new Hexo(process.cwd(),{silent:true});await h.init();
const html=await h.render.render({path,toString:true});
assert(html.includes('<head>')&&html.includes('复制链路')&&!html.includes('�'));
const dom=new JSDOM(html,{runScripts:'outside-only',url:'https://example.org/labs/logical-replication/#schema'});
const w=dom.window;
Object.assign(w,{TextEncoder,TextDecoder});
w.matchMedia=()=>({matches:true});
const keys=new Set(w.eval([...w.document.scripts].map(x=>fs.readFileSync(dir+x.getAttribute('src'),'utf8')).join('\n')+`
if(mode!=='schema')throw Error(mode);
$('searchLab').value='保存点';
$('searchLab').oninput();
const hit=$('tabs').querySelector('button:not([hidden])');
if(!hit?.textContent.includes('保存点'))throw Error('search');
hit.click();
if(mode!=='child'||hit.hidden)throw Error('topic change');
let count=0,branches=0;
for(const key of modes)for(let n=0;n<lessons[key][2].length;n++){
 choose(key,n);branches++;
 if(topicOf(key)==='-1'||$('tabs').children[modes.indexOf(key)].hidden)throw Error(key);
 if(!$('read').href.endsWith('/L'+lessons[key][3]+'/'))throw Error('series '+key);
 for(let i=0;i<frames.length;i++){seek(i);count++;if(!$('snippet').textContent) throw Error(key)}
 for(let i=frames.length-1;i>=0;i--)seek(i);
}
choose('slot',0);
for(let v=256;v<=768;v++){
 $('ack').value=v;$('ack').oninput();
 const [r,c,e]=frames.at(-1).positions;
 if(c!==Math.max(640,v)||r!==(v===768?576:256)||e!==768)throw Error(v);
}
console.log(modes.length,branches,count,'steps and 513 LSN checks');
modes`));
const config=JSON.parse(fs.readFileSync('data/knowledge/content/collections/logical-replication.json'));
const linked=new Set();
const sources=new Set();
let spine=0;
for(const id of config.series_order){
  const topic=config.series_topics[id];
  assert(topic.exercise.answer && topic.exercise.task && topic.exercise.question);
  for(const {href} of topic.labs)linked.add(href.split('#')[1]);
  const file='data/knowledge/content/documents/logical-replication-'+id+'.json';
  for(const item of JSON.parse(fs.readFileSync(file)).items){
    assert(fs.existsSync(item.source) && item.summary,item.source);
    assert(!sources.has(item.source),item.source);
    sources.add(item.source);
    if(item.spine)spine++;
  }
}
assert.deepStrictEqual(linked,keys);
console.log(config.series_order.length,'series,',sources.size,'documents,',spine,'series core articles');
w.close();
})().catch(e=>{console.error(e);process.exitCode=1})
