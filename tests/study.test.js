'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const read = name => fs.readFileSync(path.join(__dirname,'..',name),'utf8');

function progress(storage) {
  const window = {};
  vm.runInNewContext(read('themes/matery/source/labs/shared/progress.js'), {window,localStorage:storage});
  return window.StudyProgress;
}
function storage() {
  return Object.create({getItem(k){return this[k]}, setItem(k,v){this[k]=v}, removeItem(k){delete this[k]}});
}

test('article visits and read toggles preserve position; clear leaves legacy bookmarks and likes', () => {
  const data = storage(), store = progress(data);
  data['growdu:bm:x'] = JSON.stringify({title:'old',path:'x',ts:9});
  data['growdu:like:x'] = '1';
  data['unrelated'] = '1';
  store.save('post','/blog/x/',{position:.5});
  store.save('post','/blog/x/',{read:true});
  store.save('post','/blog/x/',{title:'x'});
  assert.equal(store.list('post')[0].read,true);
  store.save('post','/blog/x/',{read:false});
  assert.equal(store.read('post','/blog/x/').position,.5);
  assert.equal(store.list('post')[0].read,false);
  store.clear();
  assert.equal(store.list('post').length,0);
  assert.equal(store.list('bookmark')[0].title,'old');
  assert.equal(data['growdu:like:x'],'1');
  assert.equal(data.unrelated,'1');
});

test('finishing a lab does not imply a correct answer and replay keeps history', () => {
  const store = progress(storage());
  const save = change => store.save('lab','redis.rehash',change);
  save({answer:false}); save({step:4,total:4});
  assert.equal(store.list('lab')[0].answer,false);
  save({step:1,total:4}); save({answer:true});
  const item = store.list('lab')[0];
  assert.equal(item.finished,true);
  assert.equal(item.answer,true);
  assert.equal(item.wrong,1);
  assert.equal(item.right,1);
});

test('disabled storage and damaged records degrade independently', () => {
  const disabled = progress(undefined);
  assert.equal(disabled.save('post','x',{read:true}),false);
  assert.equal(disabled.list('post').length,0);
  const data = storage(), store = progress(data);
  data['growdu:study:v1:post:old'] = '{';
  store.save('post','new',{read:true});
  assert.equal(store.list('post').length,1);
  assert.equal(store.save('post','old',{title:'recovered'}),true);
  assert.equal(store.list('post').length,2);
});

test('worker activation only deletes obsolete caches belonging to this mount', async () => {
  const scope = 'https://example.org/blog/', events = {}, deleted = [];
  const prefix = 'growdu:'+scope+':';
  const self = {registration:{scope}, clients:{claim(){}}, addEventListener(k,v){events[k]=v}};
  const caches = {keys:async()=>[prefix+'old',prefix+'current','growdu:https://example.org/other/:old','app'],
    delete(k){deleted.push(k)}};
  vm.runInNewContext(read('source/sw.js').replace('__SW_CACHE_NAME__','current'),{self,caches,URL});
  let done;
  events.activate({waitUntil(p){done=p}});
  await done;
  assert.deepEqual(deleted,[prefix+'old']);
  events.fetch({request:{method:'GET', url:'https://example.org/other/index.html'},respondWith(){assert.fail()}});
});

test('wordcount is computed exactly once per generation, not once per footer', () => {
  let generate, count, calls = 0;
  const hexo = {extend:{filter:{register(name,fn){assert.equal(name,'before_generate');generate=fn}},
    helper:{register(name,fn){assert.equal(name,'build_totalcount');count=fn}}}};
  vm.runInNewContext(read('themes/matery/scripts/build-totalcount.js'),{hexo});
  const context = {totalcount(site){calls++;return site.result}};
  for (const result of [0,'3736k']) {
    generate();
    assert.equal(count.call(context,{result}),result);
    assert.equal(count.call(context,{result}),result);
  }
  assert.equal(calls,2);
});


test('portable study backup uses registry URLs, keeps newer entries and never recounts answers', () => {
  const src = storage(), store = progress(src);
  src['growdu:bm:private'] = 'private';
  src.unrelated = 'private';
  store.save('post','/blog/a/',{title:'lesson', position:.6});
  store.save('lab','db.demo',{step:2,total:5,branch:1,values:{setting:3},answer:false});
  const transfer = (s,root) => s.transfer({course:{articles:[root+'a/']}},[{id:'db.demo', branches:2}],root);
  const data = transfer(store,'/blog/').dump();
  assert.doesNotMatch(JSON.stringify(data), /private|blog/);
  const dest = progress(storage()), target = transfer(dest,'/');
  assert.equal(target.restore(data),2);
  assert.equal(target.restore(data),0);
  assert.equal(dest.read('post','/a/').position,.6);
  assert.equal(dest.read('lab','db.demo').wrong,1);
  assert.equal(dest.read('lab','db.demo').values.setting,3);
  data.post[0].ts = 1;
  data.post[0].position = .1;
  assert.equal(target.restore(data),0);
  assert.equal(dest.read('post','/a/').position,.6);
});

test('study import validates the whole file before writing any records', () => {
  const store = progress(storage());
  const {restore} = store.transfer({c:{articles:['/x/']}},[{id:'lab.a',branches:2}],'/');
  const post = [{id:'x/',ts:10,title:'x'}];
  const data = {version:1,post,lab:[]};
  for (const item of [{version:2}, {post:[{...post[0],id:'//other.example/'}]},
    {post:[{...post[0],position:2}]}, {lab:[{id:'lab.a',step:5,total:4,ts:10}]},
    {lab:[{id:'lab.a',step:1,total:4,ts:10,values:{other:1}}]}, {post:[...post,...post]}]) {
    assert.throws(() => restore({...data,...item}));
    assert.equal(store.list('post').length,0);
  }
});
