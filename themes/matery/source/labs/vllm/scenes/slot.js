'use strict';
// Attention 槽映射 —— 轨迹逻辑
module.exports = function run(n, pos, step) {
      const table=n?[2,5,1]:[2,3,4];
      const state={'位置':'待算','逻辑块 / 偏移':'待算','物理块':'待查','物理槽':'待算'};
      step(0,'读取块表',`物理块号依次为 ${table.join('、')}。`,state);
      const slots=[];
      for (const p of [pos-1,pos]) {
        const logical=Math.floor(p/4), offset=p%4;
        state['位置']=p;
        state['物理块']='待查';
        state['物理槽']='待算';
        state['逻辑块 / 偏移']=`${logical} / ${offset}`;
        step(1,'拆分逻辑位置','每隔四个位置切换逻辑块。',state);
        state['物理块']=table[logical];
        step(2,'按逻辑块查表','相邻逻辑块不要求相邻物理块。',state);
        state['物理槽']=table[logical]*4+offset;
        slots.push(state['物理槽']);
        step(3,'得到写入槽号',slots.length===1?'物理块起点加块内偏移。':`从槽 ${slots[0]} 到槽 ${slots[1]}，变化量为 ${slots[1]-slots[0]}。`,state);
      }
      const delta=slots[1]-slots[0];
      return delta===1?'加一':delta>1?'向前跳过多个槽':'减小';
    };
