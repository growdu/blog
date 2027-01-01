'use strict';
// TX 所有权 —— 轨迹逻辑
module.exports = function run(n, sent, step) {
      const state={'应用持有':6,'交给 PMD':0,'应用释放':0,'应用持有编号':'0–5'};
      step(0,'准备一批包','调用前六个包都由应用管理。',state);
      state['交给 PMD']=sent; state['应用持有']-=sent;
      state['应用持有编号']=sent===6?'无':Array.from({length:6-sent},(_,i)=>sent+i).join(', ');
      step(1,'读取返回值',`PMD 接受了前 ${sent} 个包，不代表已经上网线。`,state);
      if (n) { state['应用释放']=state['应用持有']; state['应用持有']=0; state['应用持有编号']='无'; }
      step(2,'处理剩余部分',n?'只释放未被接收的包。':'保存后缀，下一轮再尝试发送。',state);
      return state['应用持有'];
    };
