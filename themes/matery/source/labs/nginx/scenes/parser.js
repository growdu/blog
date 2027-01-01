'use strict';
// 分段请求行 —— 轨迹逻辑
module.exports = function run(n, count, step) {
      const line='GET / HTTP/1.1\r'+(n?'X':'\n');
      const state={'已读字节':11,'状态':'版本号','结果':'等待更多数据'};
      step(0,'已解析 GET / HTTP/','前 11 字节固定不变。',state);
      for (let i=11;i<count;i++) {
        state['已读字节']++;
        if (i===14) state['状态']='等待 LF';
        if (i===15) {
          state['状态']=line[i]==='\n'?'完成':'错误';
          state['结果']=line[i]==='\n'?'请求行完成':'请求行非法';
        }
        step(i<14?1:i===14?2:n?3:4,'读取 '+JSON.stringify(line[i]),i<14?'继续解析协议版本。':i===14?'回车本身还不是完整的 CRLF。':'检查是否为换行符。',state);
      }
      if (count<16) step(4,'保留当前状态','本批输入用尽，等待下一次可读。',state);
      return state['结果'];
    };
