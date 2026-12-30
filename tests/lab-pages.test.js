'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const Hexo = require('hexo');
const {JSDOM} = require('jsdom');
const run = require('../themes/matery/source/labs/shared/systems');
const root = path.resolve(__dirname,'..');
const base = path.join(root,'themes/matery/source/labs');
const content = path.join(root,'data/knowledge/content');
const json = name => JSON.parse(fs.readFileSync(path.join(content, name+'.json'),'utf8'));
const hexo = new Hexo(root,{silent:true});
const ready = hexo.init();
const pages = new Map();

async function open(href, prefix = '/blog', saved = {}) {
  const url = new URL(prefix+href, 'https://example.org');
  const dir = path.join(base,href.split('/')[2]);
  await ready;
  if (!pages.has(dir)) pages.set(dir, await hexo.render.render({path:path.join(dir,'index.html'),toString:true}));
  const html = pages.get(dir);
  assert.ok(html.includes('<head>') && !html.includes('�'));
  const dom = new JSDOM(html,{url,runScripts:'outside-only'});
  const w = dom.window;
  for (const [key,value] of Object.entries(saved)) w.localStorage.setItem(key,value);
  const get = id => w.document.getElementById(id);
  const timers = new Map();
  let seq = 0;
  Object.assign(w,{TextEncoder, TextDecoder, matchMedia:()=>({matches:true}),
    setInterval: fn => { timers.set(++seq,fn); return seq; }, clearInterval: id => timers.delete(id)});
  for (const el of w.document.querySelectorAll('script[src],link[rel=stylesheet]')) {
    const file = new URL(el.src || el.href);
    assert.ok(file.pathname.startsWith(prefix+'/labs/'), file.href);
    const source = fs.readFileSync(path.join(base,file.pathname.slice(prefix.length+6)),'utf8');
    if (el.src) vm.runInContext(source,dom.getInternalVMContext(),{filename:file.pathname});
  }
  return {w, get, timers};
}

test('只打开实验不写进度；恢复不会重算答题或时间，重新开始才覆盖位置', async () => {
  const name = 'growdu:study:v1:lab:redis.rehash';
  const record = JSON.stringify({id:'redis.rehash',step:2,total:4,branch:1,ts:100,wrong:1,values:{setting:2}});
  const {w,get} = await open('/labs/redis/#rehash','/blog',{[name]:record});
  try {
    assert.equal(w.localStorage.getItem(name),record);
    get('lab-continue').click();
    assert.equal(get('seek').value,'1');
    assert.equal(w.localStorage.getItem(name),record);
    get('reset').click();
    assert.equal(JSON.parse(w.localStorage.getItem(name)).step,1);
    assert.equal(JSON.parse(w.localStorage.getItem(name)).wrong,1);
  } finally { w.close(); }
});

const routes = new Map();
for (const name of fs.readdirSync(path.join(content,'collections'))) {
  const config = json('collections/'+name.replace(/\.json$/,''));
  for (const [sid,topic] of Object.entries(config.series_topics || {})) {
    if (!topic.labs?.length) continue;
    test(`实验入口与阅读回链 ${config.id}/${sid}`,async () => {
      assert.ok(config.series_order.includes(sid));
      for (const key of ['question','task','answer']) assert.ok(topic.exercise[key].trim());
      for (const {href,text} of topic.labs) {
        assert.ok(text);
        const {w,get} = await open(href);
        try {
          const key = w.location.hash.slice(1);
          assert.ok(key && w.eval('typeof mode === "string" ? mode === location.hash.slice(1) : scenes[location.hash.slice(1)]?.question === document.getElementById("question").textContent'), href);
          assert.equal((get('guide') || get('read')).pathname, `/blog/learning/${config.id}/${sid}/`,href);
          assert.equal(get('tabs').querySelector('[aria-pressed=true]').hidden,false);
        } finally { w.close(); }
      }
    });
    for (const {href} of topic.labs) {
      assert.match(href,/^\/labs\/[\w-]+\/(?:\?from=[\w-]+\/L\d+)?#[\w-]+$/);
      const url = new URL(href,'https://example.org');
      const id = url.pathname.split('/')[2];
      if (!routes.has(id)) routes.set(id,new Set());
      routes.get(id).add(url.hash.slice(1));
    }
  }
}

test('所有实验都有系列入口，正文引用指向真实场景', () => {
  const labs = fs.readdirSync(base).filter(d=>fs.existsSync(path.join(base,d,'index.html')));
  assert.deepEqual(new Set(labs),new Set(routes.keys()));
  const seen = new Set();
  for (const name of fs.readdirSync(path.join(content,'documents'))) {
    for (const item of json('documents/'+name.replace(/\.json$/,'')).items) {
      const doc = fs.readFileSync(path.join(root,item.source),'utf8');
      for (const [,id,key] of doc.matchAll(/\/labs\/([\w-]+)\/(?:\?[^#\s)]*)?#([\w-]+)/g)) {
        assert.ok(routes.get(id)?.has(key),`${item.source}: ${id}/${key}`);
        seen.add(id+'/'+key);
      }
    }
  }
  for (const [id,keys] of routes) for (const key of keys) assert.ok(seen.has(id+'/'+key),id+'/'+key);
});

test('逻辑复制主线每一章都能从正文进入实验', () => {
  const rules = JSON.parse(fs.readFileSync(path.join(root,'data/learning-path.json'),'utf8'));
  const {spine} = rules.tracks.find(t=>t.id==='logical-replication');
  assert.ok(spine.length);
  for (const {path_exact} of spine) {
    const article = ['.md','/index.md','.html'].map(ext=>path.join(root,'docs',path_exact+ext)).find(fs.existsSync);
    assert.ok(article,path_exact);
    assert.match(fs.readFileSync(article,'utf8'),/\/labs\/logical-replication\/(?:\?from=[\w-]+\/L\d+)?#[\w-]+/,path_exact);
  }
});

test('改变迁移桶数保留终点、重新判题，重置恢复所选分支的初始值', async () => {
  const {w,get}=await open('/labs/redis/#rehash','');
  try {
    assert.equal(get('guide').pathname,'/learning/redis/L3/');
    get('options').children[1].click(); // B 在最后一个旧桶
    const set = (id,value) => {
      get(id).value=value;
      get(id).dispatchEvent(new w.Event('input'));
    };
    set('seek',get('seek').max);
    get('choices').children[0].click();
    assert.match(get('answer').textContent,/答对/);
    set('setting',4);
    assert.equal(get('seek').value,get('seek').max);
    assert.equal(get('answer').textContent,'');
    assert.match(get('diagram').tBodies[0].rows[3].cells[2].textContent,/新表/);
    get('choices').children[1].click();
    assert.match(get('answer').textContent,/答对/);
    get('reset').click();
    assert.equal(get('setting').value,'2');
    assert.equal(get('seek').value,'0');
    assert.equal(get('options').children[1].getAttribute('aria-pressed'),'true');
  } finally { w.close(); }
});

for (const [id,keys] of routes) test(`播放、回退、答题和边界 ${id}`,async () => {
  const {w,get,timers}=await open(`/labs/${id}/?from=invalid#not-a-scene`,'');
  try {
    const expected = w.eval('typeof modes !== "undefined" ? modes : Object.keys(scenes)');
    assert.deepEqual(new Set(expected),keys);
    assert.ok(!(get('guide') || get('read')).pathname.includes('invalid'));
    assert.equal(get('seek').value,'0');
    get('play').click();
    assert.equal(timers.size,1);
    get('speed').onchange();
    assert.equal(timers.size,1);
    [...timers.values()][0]();
    assert.equal(get('seek').value,'1');
    get('seek').dispatchEvent(new w.KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true}));
    assert.equal(get('seek').value,'1');
    get('options').lastElementChild.click();
    assert.equal(timers.size,0);
    w.document.body.dispatchEvent(new w.KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true}));
    assert.equal(get('seek').value,'1');
    get('reset').click();
    assert.equal(get('seek').value,'0');
    if (id === 'logical-replication') return; // check-page.cjs covers the PG-specific controls.
    const models = w.document.querySelector('script[src$="shared/systems.js"]')
      ? require(path.join(base,id,'simulation.js')) : null;
    if (models) assert.deepEqual(new Set(Object.keys(models)),keys);
    for (const key of keys) {
      w.location.hash = key;
      w.dispatchEvent(new w.HashChangeEvent('hashchange'));
      const scene = models?.[key];
      if (scene) {
        assert.equal(get('options').children.length,scene.options.length);
        assert.equal(get('parameter').hidden,!scene.control);
        assert.equal(get('guide').pathname,`/learning/${id}/${scene.series}/`);
      }
      for (const [branch,btn] of [...get('options').children].entries()) {
        btn.click();
        assert.equal(get('answer').textContent,'');
        get('choices').firstElementChild.click();
        assert.ok(get('answer').textContent);
        const max = Number(get('seek').max);
        assert.ok(max>0,key);
        for (let i=0;i<=max;i++) {
          if (i) get('next').click();
          assert.equal(Number(get('seek').value),i);
          assert.ok(get('diagram').textContent && get('pseudo').querySelector('.current'), key);
        }
        assert.ok(get('next').disabled);
        for (let i=max-1;i>=0;i--) {
          get('prev').click();
          assert.equal(Number(get('seek').value),i);
        }
        assert.ok(get('prev').disabled);
        if (scene?.control) {
          const setting = get('setting');
          const {min,max,initial} = scene.control;
          assert.equal(Number(setting.value),initial);
          for (const v of [min,max]) {
            setting.value = v;
            setting.dispatchEvent(new w.Event('input'));
            assert.equal(get('answer').textContent,'');
            assert.equal(Number(get('value').textContent),v);
            const {frames,quiz} = run(scene,branch,v);
            assert.equal(Number(get('seek').max),frames.length-1);
            get('choices').children[scene.answers.indexOf(quiz[2])].click();
            assert.match(get('answer').textContent,/答对/,`${id}/${key} branch=${branch} value=${v}`);
          }
          get('reset').click();
          assert.equal(Number(setting.value),initial);
        }
      }
    }
  } finally { w.close(); }
});
