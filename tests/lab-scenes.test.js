'use strict';
// 场景拆成 scenes/*.json + scenes/*.js 之后，simulation.js 变成派生产物。
// 这条守卫钉住「产物 == 源」：派生 ≠ 正确，红了先判断是聚合漏了还是源本身错。
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const tool = require('../tools/build-lab-scenes.cjs');

const cids = tool.collections();

test('至少有一个合集把场景拆进了 scenes/（防止守卫空转）', () => {
  assert.ok(cids.length >= 1, '没有任何合集带 scenes/ 目录');
});

for (const cid of cids) {
  test(`${cid}: scenes/ 里每个场景都过 schema，且 .json 与 .js 成对`, () => {
    const list = tool.readScenes(cid); // 不合规会直接抛错
    const files = fs.readdirSync(path.join(tool.base, cid, 'scenes'));
    assert.equal(files.filter(f => f.endsWith('.json')).length, list.length);
    assert.equal(files.filter(f => f.endsWith('.js')).length, list.length);
  });

  test(`${cid}: simulation.js 与 scenes/ 源一致（键顺序、字段、run 源码）`, () => {
    const {problems} = tool.check(cid);
    assert.deepEqual(problems, []);
  });
}
