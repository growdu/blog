'use strict';
// RBD 跨对象写 —— 轨迹逻辑
module.exports = function run(n, start, step) {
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
    };
