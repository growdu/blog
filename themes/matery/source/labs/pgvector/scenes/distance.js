'use strict';
// 距离算子 —— 轨迹逻辑
module.exports = function run(n, s, step) {
      const state={'向量':'待选','点积':'待算','向量模长':'待算','A 距离':'待算','B 距离':'待算'};
      step(0,'固定查询向量','查询向量是横轴方向的单位向量。',state);
      const distances=[[1,1],[s,0]].map(([x,y],i)=>{
        const norm=Math.hypot(x,y), id='AB'[i];
        state['向量']=`${id} = [${x},${y}]`;
        state['点积']=x;
        state['向量模长']=norm.toFixed(4);
        step(1,'拆分分量','点积只取横坐标，模长还包含纵坐标。',state);
        const d=[Math.hypot(x-1,y),-x,1-x/norm,Math.abs(x-1)+Math.abs(y)][n];
        state[id+' 距离']=d.toFixed(4);
        step(2,'计算 '+id+' 的排序值',['差向量的欧氏长度。','对点积取负。','用 1 减去夹角余弦。','两个坐标差的绝对值相加。'][n],state);
        return d;
      });
      const [a,b]=distances;
      step(3,'按升序比较','比较未舍入的数值，显示保留四位小数。',state);
      return a===b?'并列':a<b?'A':'B';
    };
