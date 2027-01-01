'use strict';
// IVFFlat 探测列表 —— 轨迹逻辑
module.exports = function run(n, probes, step) {
      const q=n?79:49, distance=x=>Math.abs(q-x);
      const lists=[[0,40],[51,109],[130,150]].map(points=>({points,center:(points[0]+points[1])/2}));
      const state={'质心':lists.map(l=>l.center),'探测顺序':'待算','已读点数':0,'当前最近点':'无'};
      step(0,'读取列表中心','这里每个质心恰好是本列表两点的均值。',state);
      lists.sort((a,b)=>distance(a.center)-distance(b.center));
      state['探测顺序']=lists.map(l=>l.center).join(' → ');
      step(1,'按质心距离排序','只读取排在 probes 范围内的列表。',state);
      let nearest=null;
      for (const {points,center} of lists.slice(0,probes)) {
        for (const p of points) if (nearest===null || distance(p)<distance(nearest)) nearest=p;
        state['已读点数']+=points.length;
        state['当前最近点']=nearest;
        step(2,`扫描质心 ${center} 的列表`,`比较原向量 ${points.join('、')} 到 ${q} 的距离。`,state);
      }
      step(3,'返回第一名',`当前最小距离为 ${distance(nearest)}，未扫描的点没有参与排序。`,state);
      return String(nearest);
    };
