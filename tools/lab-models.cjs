'use strict';
// Read the same models the standalone pages run; there is no second scene list.
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const base = path.resolve(__dirname, '../themes/matery/source/labs');
const run = require(path.join(base, 'shared/systems.js'));
const models = {};
for (const cid of fs.readdirSync(base).sort()) {
  const dir = path.join(base, cid);
  if (cid === 'shared' || !fs.statSync(dir).isDirectory()) continue;
  if (cid === 'logical-replication') {
    const context = vm.createContext({TextEncoder, TextDecoder});
    for (const file of ['source','protocol','kernel','workshop','wire','practice','simulation']) {
      vm.runInContext(fs.readFileSync(path.join(dir, file+'.js'), 'utf8'), context);
    }
    const {lessons, simulate} = vm.runInContext('({lessons,simulate})', context);
    for (const [key, [title, question, options, series]] of Object.entries(lessons)) {
      models[cid+'.'+key] = {title, question, series:'L'+series, options, steps:simulate(key,0).length};
    }
  } else {
    const model = require(path.join(dir,'simulation.js'));
    const algorithm = cid === 'algorithms';
    for (const [key, scene] of Object.entries(algorithm ? model.scenes : model)) {
      const {name:title, question, series, options} = scene;
      const steps = (algorithm ? model.simulate(key,0) : run(scene,0)).frames.length;
      models[cid+'.'+key] = {title, question, series, options, steps};
    }
  }
}
process.stdout.write(JSON.stringify(models));
