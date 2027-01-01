'use strict';
// 系统调用字节计数 —— 轨迹逻辑
module.exports = function run(n, result, step) {
      const state={'请求 KiB':8,'配对记录':n?'无':'存在','返回值':'—','新增 KiB':0};
      step(0,'记下请求长度','入口不能预知内核会接受多少数据。',state);
      state['返回值']=result<0?'错误':`${result} KiB`;
      step(1,'返回时查临时记录',n?'缺少对应记录，本次不计入。':'同一线程的调用可以配对。',state);
      if (n) return '无法配对';
      state['新增 KiB']=Math.max(result,0);
      step(2,'累计实际字节数',result>0?'使用正返回值，不用请求长度。':'错误或零返回都没有新增字节。',state);
      state['配对记录']='无';
      step(3,'清理临时状态','下一次调用重新记账。',state);
      return result===8?'完整写入':result>0?'部分写入':'没有新增';
    };
