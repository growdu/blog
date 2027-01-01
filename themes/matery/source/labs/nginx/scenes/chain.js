'use strict';
// 短写与输出链 —— 轨迹逻辑
module.exports = function run(n, written, step) {
      const lengths=n?[7,3]:[4,6];
      const state={'A pos/last':`0/${lengths[0]}`,'B pos/last':`0/${lengths[1]}`,'待核销 B':written,'链首':'A'};
      step(0,'取得写出结果','链中共有十字节待发。',state);
      for (const [i,len] of lengths.entries()) {
        const key='AB'[i], sent=Math.min(state['待核销 B'],len);
        state[key+' pos/last']=`${sent}/${len}`; state['待核销 B']-=sent;
        step(2,'推进 '+key,`该段实际写出 ${sent} 字节。`,state);
        if (sent<len) break;
        state['链首']=i?'链已空':'B';
      }
      step(3,'保存续写位置','已经送出的数据不会重新排队。',state);
      return state['链首'];
    };
