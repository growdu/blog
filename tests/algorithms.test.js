const { test } = require('node:test');
const assert = require('node:assert/strict');
const { scenes, simulate } = require('../themes/matery/source/labs/algorithms/simulation');
const collection = require('../data/knowledge/content/collections/algorithms.json');

test('each collection link opens the intended scene in series order', () => {
  const links = collection.series_order.flatMap(id => collection.series_topics[id].labs);
  assert.deepEqual(links.map(link => link.href), Object.keys(scenes).map(id => '/labs/algorithms/#'+id));
});

const expected = {
  array: [3,5,0], order: ['C','A'], sort: [3,10,0],
  binary: [3,1,3,3], hash: [5,1,3], bfs: [3,1,'不可达'], dfs: ['能','有环','能'],
  bst: [3,5,2], btree: [4,2,2], rbtree: [1,2,0,0], skiplist: [4,3,'nil'],
  greedy: [3,3,3], dp: [12,10,12], window: [13,11,21],
  bubble: [9,4,10,10], selection: [10,10,10,10], quick: [6,10,10,8],
  merge: [7,7,5,7], heap: [9,12,10,9]
};

for (const [id, scene] of Object.entries(scenes)) {
  scene.options.forEach((option, i) => test(scene.name+' / '+option, () => {
    const { frames, quiz } = simulate(id,i);
    assert.ok(frames.length > 1);
    assert.ok(frames.every(f => scene.code[f.line] && f.reason && f.action));
    assert.equal(quiz[2], expected[id][i]);
    assert.ok(quiz[1].includes(quiz[2]));
    const first = frames[0], last = frames.at(-1);
    if (['sort','bubble','selection','quick','merge','heap'].includes(id)) assert.deepEqual(last.a, [...first.a].sort((a,b)=>a-b));
    if (id === 'array') {
      assert.equal(last.a.indexOf(9), [2,0,5][i]);
      assert.deepEqual(last.a.filter(n=>n!==9), [2,4,6,8,10]);
    }
    if (id === 'order') assert.ok(last.a.every(v=>v===null));
    if (id === 'hash') assert.equal(last.a[quiz[2]], [24,20,10][i]);
    if (id === 'binary') assert.equal(last.active[0], [-1,3,0,6][i]);
    if (id === 'bfs') assert.equal(last.graph.path.join(''), ['ABDF','AF',''][i]);
  }));
}

test('red-black insertions preserve sorted keys, black height and no adjacent reds',()=>{
  scenes.rbtree.options.forEach((_,i)=>{
    const {nodes,edges}=simulate('rbtree',i).frames.at(-1).graph;
    const root=nodes.find(n=>!edges.some(e=>e[1]===n[0]));
    assert.equal(root[4],'black');
    function walk(key,lo,hi,parentRed){
      if(key===undefined)return 1;
      assert.ok(lo<key && key<hi);
      const red=nodes.find(n=>n[0]===key)[4]==='red';
      assert.ok(!(red && parentRed));
      const children=edges.filter(e=>e[0]===key).map(e=>e[1]);
      const left=walk(children.find(v=>v<key),lo,key,red);
      assert.equal(left,walk(children.find(v=>v>key),key,hi,red));
      return left+Number(!red);
    }
    walk(root[0],-Infinity,Infinity,false);
  });
});

test('weighted scheduling picks compatible jobs and beats earliest finish on the counterexample',()=>{
  const plan=id=>simulate(id,0).frames.at(-1).graph.chosen;
  assert.deepEqual(plan('greedy'),[0,1,3]);
  assert.deepEqual(plan('dp'),[2]);
  assert.match(simulate('dfs',1).frames.at(-1).reason,/UI → Core → UI/);
  assert.match(simulate('btree',0).frames.at(-1).state,/18 · 20 · 30 · 36 · 38 · 40 · 42/);
});
