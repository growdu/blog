'use strict';
// location 查找 —— 轨迹逻辑
module.exports = function run(n, digit, step) {
      const uri=`/img/${digit}.png`, exact=uri==='/img/0.png';
      const state={'URI':uri,'候选':exact?'精确匹配':'无','正则':'未检查'};
      step(0,'检查精确规则',exact?'精确命中，查找结束。':'继续寻找前缀。',state);
      if (!exact) {
        state['候选']='前缀匹配';
        step(1,'保留 /img/',n?'^~ 阻止本层正则检查。':'普通前缀还可能被正则替代。',state);
        if (!n) {
          const hit=/\/[5-9]\.png$/.test(uri);
          state['正则']=hit?'命中':'不匹配';
          if (hit) state['候选']='正则匹配';
          step(2,'测试文件名','只有数字 5 到 9 会匹配。',state);
        }
      }
      step(3,'应用选中配置',`本次采用${state['候选']}。`,state);
      return state['候选'];
    };
