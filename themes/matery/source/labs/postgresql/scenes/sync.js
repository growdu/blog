'use strict';
// 同步复制 —— 轨迹逻辑
module.exports = function run(n, value, step) {
      const names=['本地刷盘','备库写入','备库刷盘','备库回放'];
      names.forEach((name,i)=>step(i,name,[
        'local 只要求主库本地持久化。','备库操作系统已收到写入，断电保障尚不同于 fsync。',
        'on 等到同步备库持久化。','现在备库上的新快照才能读到这次提交。'
      ][i],{'主库刷盘':'完成','备库进度':i?name:'未反馈','客户端':i>=n?'已返回':'等待','备库新查询':i===3?'可见':'不可见'}));
      return names[n];
    };
