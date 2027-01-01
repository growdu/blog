'use strict';
// 由 tools/build-lab-scenes.cjs 从 scenes/ 聚合生成，请勿手改。
const scenes = {
  quorum: {
    series: "L2",
    name: "MON 多数派",
    question: "网络分区后，两侧都能更新集群状态吗？",
    options: [
      "MonMap 有 4 个成员",
      "MonMap 有 5 个成员"
    ],
    control: {"label":"分区 A 的 MON 数","min":1,"max":4,"initial":2},
    predict: "哪侧单独具备多数票？",
    answers: [
      "A",
      "B",
      "都没有"
    ],
    hint: "门槛按整个 MonMap 计算，不能按当前看得见的成员重新算。",
    boundary: "所有 MON 均为有投票权的成员，分区内互通且状态齐全。只判断多数票条件，不模拟选举耗时、租约或 OSD 数据读写。",
    code: [
      "majority = floor(total/2) + 1",
      "check A against majority",
      "check B against same majority"
    ],
    run: function run(n, a, step) {
      const total=4+n,b=total-a,need=Math.floor(total/2)+1;
      const state={'总成员':total,'多数门槛':need,'A 票数':'—','B 票数':'—'};
      step(0,'读取同一版 MonMap','恰好半数不够。',state);
      state['A 票数']=a;
      step(1,'统计 A 侧',a>=need?'A 侧已有多数。':`还差 ${need-a} 票。`,state);
      state['B 票数']=b;
      step(2,'统计 B 侧',b>=need?'B 侧已有多数。':'B 侧没有多数。',state);
      return a>=need?'A':b>=need?'B':'都没有';
    }
  },
  rbd: {
    series: "L5",
    name: "RBD 跨对象写",
    question: "同样写 8 KiB，什么时候要拆成两次对象写？",
    options: [
      "写 8 KiB",
      "写 4 KiB"
    ],
    control: {"label":"写起点（KiB）","min":4086,"max":4098,"initial":4092},
    predict: "涉及几个对象？",
    answers: [
      1,
      2
    ],
    hint: "写区间右端不包含在内。写到边界和越过边界不同。",
    boundary: "默认条带布局，4 MiB 对象，stripe_count=1。只算数据范围映射，忽略快照、copyup、日志、合并和副本写。",
    code: [
      "end = offset + length",
      "object, local = divmod(offset, 4096)",
      "size = min(end-offset, 4096-local)",
      "offset += size; repeat until end"
    ],
    run: function run(n, start, step) {
      const end=start+(n?4:8);
      const state={'镜像区间 KiB':`[${start}, ${end})`,'对象号':'—','对象内偏移 KiB':'—','本段 KiB':0,'剩余 KiB':end-start};
      step(0,'确定写入范围','4096 KiB 起属于下一个对象。',state);
      let count=0;
      for (let offset=start;offset<end;) {
        const local=offset%4096, size=Math.min(end-offset,4096-local);
        state['对象号']=Math.floor(offset/4096); state['对象内偏移 KiB']=local; state['本段 KiB']=0;
        step(1,'定位当前对象',`本对象还有 ${4096-local} KiB 空间。`,state);
        offset+=size; count++;
        state['本段 KiB']=size; state['剩余 KiB']=end-offset;
        step(2,'生成对象写',offset<end?'下一段从新对象的偏移 0 开始。':'已经覆盖整个写区间。',state);
      }
      return count;
    }
  }
};
if (typeof module !== 'undefined') module.exports = scenes;
else mountSystemsLab('ceph', scenes);
