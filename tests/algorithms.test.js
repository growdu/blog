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
  binary: [3,1,3,3], hash: [5,1,3], bfs: [3,1,'不可达']
};

for (const [id, scene] of Object.entries(scenes)) {
  scene.options.forEach((option, i) => test(scene.name+' / '+option, () => {
    const { frames, quiz } = simulate(id,i);
    assert.ok(frames.length > 1);
    assert.ok(frames.every(f => scene.code[f.line] && f.reason && f.action));
    assert.equal(quiz[2], expected[id][i]);
    assert.ok(quiz[1].includes(quiz[2]));
    const first = frames[0], last = frames.at(-1);
    if (id === 'sort') assert.deepEqual(last.a, [...first.a].sort((a,b)=>a-b));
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
