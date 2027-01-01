'use strict';
// 查询统计归并 —— 轨迹逻辑
module.exports = function run(n, value, step) {
      const state={'条件':'t.id = 1','用户':'A','查询标识':'Q1','A / Q1 次数':1,'其他条目次数':0};
      step(0,'统计第一条查询','此时只有 A 的一条统计。',state);
      state['条件']=`${n===2?'u':'t'}.id = ${value}`;
      state['用户']=n===1?'B':'A'; state['查询标识']=n===2?'Q2':'Q1';
      step(1,'分析第二条查询',n===2?'解析出的表 OID 变了。':'整数常量用同一类型的占位符表示。',state);
      const match=state['用户']==='A' && state['查询标识']==='Q1';
      state[match?'A / Q1 次数':'其他条目次数']++;
      step(2,'按完整统计键聚合',match?'原条目的 calls 加一。':'新建条目，原条目不变。',state);
      return match?1:2;
    };
