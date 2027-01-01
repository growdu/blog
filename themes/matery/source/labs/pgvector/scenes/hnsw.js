'use strict';
// HNSW 候选搜索 —— 轨迹逻辑
module.exports = function run(n, ef, step) {
      const x={E:8,A:3,B:4,C:1}, edges={E:['A','B'],A:['E'],B:['E','C'],C:['B']};
      const entry=n?'B':'E', queue=[entry], best=[entry], seen=new Set(queue);
      const byDistance=(a,b)=>Math.abs(x[a])-Math.abs(x[b]);
      const names=ids=>ids.map(id=>`${id}(${x[id]})`).join(' ') || '空';
      const show=(line,action,reason)=>step(line,action,reason,{'待扩展':names(queue),'保留结果':names(best),'已访问':[...seen].join(' '),'距最远保留点':x[best.at(-1)]});
      show(0,'初始化入口','括号内是到查询点的距离，待扩展队列与保留集合分开维护。');
      while (queue.length) {
        const current=queue.shift(), stop=byDistance(current,best.at(-1))>0;
        show(1,`取出 ${current}`,stop?'队首已比保留集合最远点更远，停止。':'继续沿边检查邻居。');
        if (stop) break;
        for (const id of edges[current]) {
          if (seen.has(id)) continue;
          seen.add(id);
          const accept=best.length<ef || byDistance(id,best.at(-1))<0;
          show(2,`检查 ${id}`,accept?'还有名额或能替换更远的点。':'保留集合已满，且这个点不够近。');
          if (!accept) continue;
          queue.push(id); queue.sort(byDistance);
          best.push(id); best.sort(byDistance);
          if (best.length>ef) best.pop();
          show(3,'更新两份集合','结果只留最近的 ef 项，待扩展队列独立排序。');
        }
      }
      show(4,'取第一名',best[0]==='C'?'经过 B 找到了 C。':'没有走到 B 的另一侧，错过 C。');
      return best[0];
    };
