'use strict';
// 训练显存分片 —— 轨迹逻辑
module.exports = function run(n, params, step) {
      const state={'参数 GB':0,'梯度 GB':0,'Adam GB':0,'单卡合计 GB':0};
      step(0,'列出三类常驻数据','先只计算一个数据并行成员的份额。',state);
      ['参数 GB','梯度 GB','Adam GB'].forEach((key,i)=>{
        const split=n>=3-i;
        state[key]=params*[2,2,12][i]/(split?4:1);
        state['单卡合计 GB']+=state[key];
        step(i+1,'计入 '+key,split?'此项四张卡均分。':'此项每张卡都有完整副本。',state);
      });
      const used=state['单卡合计 GB'];
      return used>24?'超过预算':used===24?'刚好用尽':'低于预算';
    };
