'use strict';
// PSYNC 续传 —— 轨迹逻辑
module.exports = function run(n, processed, step) {
      const request = processed+1, valid = n===0 || n===3 || (n===1 && request<=105);
      const available = n!==3 && request>=100 && request<=110;
      const view = {'请求偏移':request,'复制 ID':'待核验','可请求范围':'待检查','回复':'等待'};
      step(0,'副本申请下一字节',`已处理 ${processed}，不需要重传这一字节。`,view);
      view['复制 ID'] = valid?'匹配':'不匹配';
      step(1,'核对复制历史',n===1?'上任 ID 只覆盖分叉前的共同历史。':'偏移相同并不能证明复制历史相同。',view);
      if (valid) {
        view['可请求范围'] = n===3?'无':'100 … 110';
        step(2,'检查积压缓冲区','请求 110 表示已经追平，仍可接续。',view);
      }
      const answer = valid && available?'CONTINUE':'FULLRESYNC';
      view['回复'] = answer;
      step(3,'决定同步方式',answer==='CONTINUE'?`需要补发 ${110-request} 字节。`:'无法从指定历史和位置续传，改走全量同步。',view);
      return answer;
    };
