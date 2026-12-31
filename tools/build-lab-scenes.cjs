'use strict';
// 从 scenes/*.json（元数据）+ scenes/*.js（run）聚合生成 <cid>/simulation.js。
//
//   node tools/build-lab-scenes.cjs                  重建所有带 scenes/ 的合集
//   node tools/build-lab-scenes.cjs <cid> [...]      只重建指定合集
//   node tools/build-lab-scenes.cjs --check [...]    只校验「产物 == 源」，不写文件
//   node tools/build-lab-scenes.cjs --extract <cid>  从现有 simulation.js 反向生成 scenes/（一次性迁移）
//
// 约定：文件名即 key（JSON 里不写 key）；order 决定聚合顺序，也就是页面 tab 顺序；
// run 不写在 JSON 里，由同名 .js 的 module.exports 提供。
const fs = require('node:fs');
const path = require('node:path');

const base = path.resolve(__dirname, '../themes/matery/source/labs');
const KEY_RE = /^[a-z][a-z0-9_]*$/;
// JSON 里允许出现的字段。steps 是给声明式轨迹预留的键，本轮只透传、不实现。
const FIELDS = ['series', 'name', 'question', 'options', 'control', 'predict', 'answers', 'hint', 'boundary', 'code', 'steps'];
const REQUIRED = ['series', 'name', 'question', 'options', 'predict', 'answers', 'hint', 'boundary', 'code'];
const TEXT = ['series', 'name', 'question', 'predict', 'hint', 'boundary'];

function fail(msg) { throw new Error(msg); }

// 与 tests/systems.test.js 的断言同口径，只是提前到构建期。
function validate(meta, key, orders) {
  const at = `scenes/${key}.json`;
  if (!KEY_RE.test(key)) fail(`${at}: 文件名即 key，必须是小写字母开头、只含小写字母/数字/下划线`);
  if (!Number.isInteger(meta.order)) fail(`${at}: order 必须是整数`);
  if (orders.has(meta.order)) fail(`${at}: order ${meta.order} 与 scenes/${orders.get(meta.order)}.json 重复`);
  orders.set(meta.order, key);
  for (const k of Object.keys(meta)) {
    if (k !== 'order' && k !== '_note' && !FIELDS.includes(k)) fail(`${at}: 未知字段 ${k}`);
  }
  for (const k of REQUIRED) if (meta[k] === undefined) fail(`${at}: 缺字段 ${k}`);
  for (const k of TEXT) {
    if (typeof meta[k] !== 'string' || !meta[k].trim()) fail(`${at}: ${k} 必须是非空字符串`);
  }
  for (const k of ['options', 'answers', 'code']) {
    if (!Array.isArray(meta[k]) || meta[k].length < 2) fail(`${at}: ${k} 必须是至少 2 项的数组`);
  }
  if (meta.code.some(c => typeof c !== 'string' || !c.trim())) fail(`${at}: code 每一项必须是非空字符串`);
  if (meta.answers.some(a => typeof a !== 'string' && typeof a !== 'number')) fail(`${at}: answers 每一项必须是字符串或数字`);
  // lab-pages.test.js 用 answers.indexOf(quiz[2]) 定位选项，重复项会让定位落到第一项。
  const seen = new Set(meta.answers.map(a => typeof a + ':' + a));
  if (seen.size !== meta.answers.length) fail(`${at}: answers 不能有重复项`);
  if (meta.steps !== undefined && !Array.isArray(meta.steps)) fail(`${at}: steps 必须是数组`);
  if (meta.control !== undefined) {
    const c = meta.control;
    const step = c.step ?? 1;
    if (typeof c.label !== 'string' || !c.label.trim()) fail(`${at}: control.label 必须是非空字符串`);
    for (const k of ['min', 'max', 'initial']) {
      if (typeof c[k] !== 'number' || !Number.isFinite(c[k])) fail(`${at}: control.${k} 必须是有限数字`);
    }
    if (!(c.min < c.max)) fail(`${at}: control.min 必须小于 max`);
    if (!(c.min <= c.initial && c.initial <= c.max)) fail(`${at}: control.initial 必须在 min 与 max 之间`);
    if (!(step > 0)) fail(`${at}: control.step 必须大于 0`);
    if ((c.initial - c.min) % step !== 0) fail(`${at}: control.initial 必须落在 step 网格上`);
  }
}

function sceneDir(cid) { return path.join(base, cid, 'scenes'); }

function readScenes(cid) {
  const dir = sceneDir(cid);
  const files = fs.readdirSync(dir).sort();
  const jsons = files.filter(f => f.endsWith('.json'));
  if (!jsons.length) fail(`${cid}: scenes/ 里没有 .json`);
  for (const f of files.filter(f => f.endsWith('.js'))) {
    if (!files.includes(f.slice(0, -3) + '.json')) fail(`${cid}: scenes/${f} 缺同名 .json（元数据）`);
  }
  const orders = new Map();
  const list = jsons.map(f => {
    const key = f.slice(0, -5);
    if (!files.includes(key + '.js')) fail(`${cid}: scenes/${f} 缺同名 .js（run）`);
    let meta;
    try {
      meta = JSON.parse(fs.readFileSync(path.join(dir, f), 'utf8'));
    } catch (e) {
      fail(`${cid}: scenes/${f} 不是合法 JSON —— ${e.message}`);
    }
    validate(meta, key, orders);
    const mod = require(path.join(dir, key + '.js'));
    if (typeof mod !== 'function') fail(`${cid}: scenes/${key}.js 必须 module.exports 一个函数`);
    const src = mod.toString();
    if (!/^(function|async|\()/.test(src)) {
      fail(`${cid}: scenes/${key}.js 导出的函数源码必须以 function / async / ( 开头（对象方法简写无法内联）`);
    }
    return {key, meta, run: src};
  });
  return list.sort((a, b) => a.meta.order - b.meta.order);
}

function value(v, indent) {
  if (Array.isArray(v)) {
    if (!v.length) return '[]';
    const pad = ' '.repeat(indent + 2);
    return '[\n' + v.map(i => pad + JSON.stringify(i)).join(',\n') + '\n' + ' '.repeat(indent) + ']';
  }
  return JSON.stringify(v);
}

function render(cid, list) {
  const blocks = list.map(({key, meta, run}) => {
    const lines = FIELDS.filter(f => meta[f] !== undefined).map(f => `    ${f}: ${value(meta[f], 4)}`);
    // run 原样内联，不重排缩进：守卫要比对 run.toString()，重缩进会让「产物 == 源」永远红。
    lines.push(`    run: ${run}`);
    return `  ${key}: {\n${lines.join(',\n')}\n  }`;
  });
  return [
    "'use strict';",
    '// 由 tools/build-lab-scenes.cjs 从 scenes/ 聚合生成，请勿手改。',
    'const scenes = {',
    blocks.join(',\n'),
    '};',
    "if (typeof module !== 'undefined') module.exports = scenes;",
    `else mountSystemsLab('${cid}', scenes);`,
    ''
  ].join('\n');
}

function loadProduct(cid) {
  const file = path.join(base, cid, 'simulation.js');
  delete require.cache[require.resolve(file)];
  return require(file);
}

// 产物与源是否一致：键顺序（= tab 顺序）、逐字段元数据、run 源码。
function check(cid) {
  const list = readScenes(cid);
  const actual = loadProduct(cid);
  const problems = [];
  const expectedKeys = list.map(s => s.key);
  const actualKeys = Object.keys(actual);
  if (expectedKeys.join() !== actualKeys.join()) {
    problems.push(`键顺序不同\n  源  : ${expectedKeys.join(',')}\n  产物: ${actualKeys.join(',')}`);
  }
  for (const {key, meta, run} of list) {
    const scene = actual[key];
    if (!scene) { problems.push(`产物缺 ${key}`); continue; }
    for (const f of FIELDS) {
      const a = JSON.stringify(meta[f] ?? null);
      const b = JSON.stringify(scene[f] ?? null);
      if (a !== b) problems.push(`${key}.${f} 不同\n  源  : ${a}\n  产物: ${b}`);
    }
    if (typeof scene.run !== 'function') problems.push(`${key}.run 不是函数`);
    else if (scene.run.toString() !== run) problems.push(`${key}.run 源码不同`);
  }
  for (const k of actualKeys) if (!expectedKeys.includes(k)) problems.push(`产物多出 ${k}`);
  return {problems, count: list.length};
}

function build(cid) {
  const list = readScenes(cid);
  fs.writeFileSync(path.join(base, cid, 'simulation.js'), render(cid, list));
  return list.length;
}

function extract(cid) {
  const dir = sceneDir(cid);
  if (fs.existsSync(dir) && fs.readdirSync(dir).length) fail(`${cid}: scenes/ 已存在且非空，extract 只用于一次性迁移`);
  const scenes = loadProduct(cid);
  fs.mkdirSync(dir, {recursive: true});
  Object.entries(scenes).forEach(([key, scene], i) => {
    const {run, ...meta} = scene;
    const out = {order: i + 1};
    for (const f of FIELDS) if (meta[f] !== undefined) out[f] = meta[f];
    fs.writeFileSync(path.join(dir, key + '.json'), JSON.stringify(out, null, 2) + '\n');
    const src = run.toString();
    const fn = /^(function|async|\()/.test(src) ? src : 'function ' + src;
    fs.writeFileSync(path.join(dir, key + '.js'), `'use strict';\n// ${meta.name} —— 轨迹逻辑\nmodule.exports = ${fn};\n`);
  });
  return Object.keys(scenes).length;
}

function collections() {
  return fs.readdirSync(base)
    .filter(d => d !== 'shared' && fs.existsSync(sceneDir(d)))
    .sort();
}

function main(argv) {
  const args = argv.slice(2);
  if (args[0] === '--extract') {
    if (!args[1]) fail('--extract 需要一个合集 id');
    for (const cid of args.slice(1)) console.log(`✔ ${cid}: 抽出 ${extract(cid)} 个场景到 scenes/`);
    return 0;
  }
  const checkOnly = args.includes('--check');
  const targets = args.filter(a => !a.startsWith('--'));
  const cids = targets.length ? targets : collections();
  if (!cids.length) { console.log('没有带 scenes/ 的合集'); return 0; }
  let bad = 0;
  for (const cid of cids) {
    try {
      if (checkOnly) {
        const {problems, count} = check(cid);
        if (problems.length) { bad++; console.log(`✗ ${cid}:\n${problems.map(p => '  ' + p).join('\n')}`); }
        else console.log(`✔ ${cid}: 产物与 scenes/ 一致（${count} 个场景）`);
      } else {
        console.log(`✔ ${cid}: 重建 ${build(cid)} 个场景`);
      }
    } catch (e) {
      bad++;
      console.log(`✗ ${cid}: ${e.message}`);
    }
  }
  return bad ? 1 : 0;
}

if (require.main === module) process.exitCode = main(process.argv);
module.exports = {base, FIELDS, validate, readScenes, render, check, build, extract, collections};
