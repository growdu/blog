'use strict';
// 由 tools/build-lab-scenes.cjs 从 scenes/ 聚合生成，请勿手改。
const scenes = {
  distance: {
    series: "L1",
    name: "距离算子",
    question: "只放大一个向量的长度，最近邻会变吗？",
    options: [
      "L2 <->",
      "负内积 <#>",
      "余弦距离 <=>",
      "L1 <+>"
    ],
    control: {"label":"B 的横坐标 s","min":1,"max":5,"initial":3},
    predict: "按距离升序，A 和 B 谁在前？",
    answers: [
      "A",
      "B",
      "并列"
    ],
    hint: "比较与 [1,0] 的距离。内积取负后才能用升序找最大值，余弦会消掉正比例缩放。",
    boundary: "A = [1,1]，B = [s,0]，均非零。逐点精确计算，不模拟浮点舍入或索引扫描；相等时保留并列。",
    code: [
      "q = [1,0]; points = [[1,1],[s,0]]",
      "compute dot, norms, differences",
      "apply selected distance",
      "compare ascending"
    ],
    run: function run(n, s, step) {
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
    }
  },
  dimensions: {
    series: "L2",
    name: "HNSW 维度上限",
    question: "列能存下 3072 维向量，为什么建 HNSW 索引还会失败？",
    options: [
      "vector",
      "halfvec"
    ],
    control: {"label":"声明维度","min":1900,"max":4100,"initial":3072},
    predict: "只看维度检查，能否建立这个索引？",
    answers: [
      "可以",
      "超过索引上限"
    ],
    hint: "类型上限和访问方法上限分开检查。半精度的每个元素只需两字节。",
    boundary: "按文中版本的稠密类型和 HNSW 适配表，列声明有效，上限分别为 2000 和 4000 维。只列数据区字节数，不推算页内元组布局。",
    code: [
      "check dimension ≤ 16000",
      "payload = dimension * elementBytes",
      "check dimension ≤ typeInfo.maxDimensions"
    ],
    run: function run(n, dim, step) {
      const limit=n?4000:2000;
      const state={'列维度':dim,'元素区 B':'待算','索引上限':'待查','检查':'列类型通过'};
      step(0,'先检查列类型','两种类型在这个滑块范围内都允许建列。',state);
      state['元素区 B']=dim*(n?2:4);
      step(1,'核算元素区',n?'每个 half 元素占两字节。':'每个 float4 占四字节。',state);
      state['索引上限']=limit;
      state['检查']=dim>limit?'超过索引上限':'可以';
      step(2,'读取适配表','与所选类型的 HNSW 上限比较，等于上限也通过。',state);
      return state['检查'];
    }
  },
  hnsw: {
    series: "L3",
    name: "HNSW 候选搜索",
    question: "最近的入口邻居是死路，ef_search 多留一项能绕过去吗？",
    options: [
      "从 E 进入底层",
      "上层已带到 B"
    ],
    control: {"label":"ef_search 候选上限","min":1,"max":4,"initial":1},
    predict: "搜索最终返回哪个点？",
    answers: [
      "A",
      "C"
    ],
    hint: "按距离优先扩展，保留结果已满时，较远的桥接点可能进不了队列。",
    boundary: "只模拟第 0 层，查询 0，坐标 E=8、A=3、B=4、C=1；双向边 A–E–B–C。每点一行，不做过滤、迭代扫描和删除处理。",
    code: [
      "queue = best = [entry]",
      "pop nearest; stop if worse than worst(best)",
      "visit unseen neighbors",
      "if accepted: push; trim best to ef",
      "return nearest(best)"
    ],
    run: function run(n, ef, step) {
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
    }
  },
  probes: {
    series: "L4",
    name: "IVFFlat 探测列表",
    question: "最近的质心所在列表，一定包含最近的向量吗？",
    options: [
      "查询 49（靠近分界）",
      "查询 79（靠近质心）"
    ],
    control: {"label":"probes","min":1,"max":3,"initial":1},
    predict: "扫描结果里的第一名是哪个坐标？",
    answers: [
      "40",
      "51"
    ],
    hint: "先按到质心的距离选择列表，再比较选中列表里的所有原向量。",
    boundary: "一维 L2，三个列表 [0,40]、[51,109]、[130,150]。固定用索引路径模拟，不考虑规划器在 probes 等于列表数时改选全表扫描。",
    code: [
      "centers = mean(each list)",
      "rank lists by |q − center|",
      "scan points in first probes lists",
      "return argmin |q − point|"
    ],
    run: function run(n, probes, step) {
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
    }
  },
  average: {
    series: "L5",
    name: "并行向量平均",
    question: "两个 worker 各算一次平均，再把结果除以二，哪里会出错？",
    options: [
      "A 有 1 行",
      "A 有 3 行"
    ],
    control: {"label":"B 的行数","min":1,"max":5,"initial":2},
    predict: "合并后的正确均值，第一维相对 3 是多少？",
    answers: [
      "小于 3",
      "等于 3",
      "大于 3"
    ],
    hint: "并行合并的是计数和逐维累加值，不是局部均值。",
    boundary: "A 的每行是 [1,4]，B 的每行是 [5,0]。只算非空输入，不模拟浮点舍入和 PostgreSQL 的并行计划选择。",
    code: [
      "left = [count, sumX, sumY]",
      "right = [count, sumX, sumY]",
      "combined = left + right",
      "avg = sums / combined.count"
    ],
    run: function run(n, b, step) {
      const a=n?3:1, left=[a,a,4*a], right=[b,5*b,0];
      const state={'A 状态':left,'B 状态':'待算','合并状态':'待算','最终均值':'待算'};
      step(0,'收集 A','第一项记录行数，后面是两维之和。',state);
      state['B 状态']=right;
      step(1,'收集 B','若直接平均两个局部均值，会恒得 [3,2]。',state);
      const merged=left.map((v,i)=>v+right[i]);
      state['合并状态']=merged;
      step(2,'执行合并函数','把计数也相加，保留每个分区的实际权重。',state);
      const [count,x,y]=merged;
      state['最终均值']=`[${(x/count).toFixed(3)}, ${(y/count).toFixed(3)}]`;
      step(3,'逐维除以总行数','两边行数一样时，直接平均才碰巧正确。',state);
      return x===3*count?'等于 3':x>3*count?'大于 3':'小于 3';
    }
  },
  bound: {
    series: "L6",
    name: "KNN 下界",
    question: "能把质心距离当作整棵子树的下界吗？",
    options: [
      "包围区间下界",
      "误用质心距离"
    ],
    control: {"label":"未访问子树中较近的点","min":1,"max":9,"initial":2},
    predict: "按这个估计提前停止，会漏掉更近的点吗？",
    answers: [
      "会",
      "不会"
    ],
    hint: "下界必须不大于所有真实距离。质心距离可能比其中一个点远很多。",
    boundary: "用一维最近邻解释 GiST 的下界条件。查询 0，已知候选 5，另一子树仅含滑块点和 14。误用分支是反例，不是 pgvector 的执行代码。",
    code: [
      "best = 5",
      "estimate = minPoint or centroid",
      "if estimate ≤ best: visit subtree",
      "compare with exhaustive minimum"
    ],
    run: function run(n, near, step) {
      const estimate=n?(near+14)/2:near;
      const state={'当前最近点':5,'子树估计距离':'待算','访问子树':'待定','全扫最近点':'待算'};
      step(0,'先找到一个候选','要提前停止，须能排除所有更近的点。',state);
      state['子树估计距离']=estimate;
      step(1,'估计未访问子树',n?'质心是两点的均值。':'区间完全在查询点右边，最近端点给出下界。',state);
      const visit=estimate<=state['当前最近点'];
      state['访问子树']=visit?'是':'否';
      if (visit) state['当前最近点']=Math.min(5,near,14);
      step(2,'根据估计决定是否继续',visit?'这个区域仍可能改写结果。':'估计已比当前候选远，提前停止。',state);
      state['全扫最近点']=Math.min(5,near,14);
      step(3,'用全扫核对','即使某次猜对了，也不能证明估计总是合法下界。',state);
      return state['当前最近点']>state['全扫最近点']?'会':'不会';
    }
  },
  recall: {
    series: "L7",
    name: "过滤与召回率",
    question: "LIMIT 3 已经返回三行，为什么 Recall@3 还不到 100%？",
    options: [
      "固定候选窗口",
      "允许补扫至够三行",
      "未漏 D，允许补扫"
    ],
    control: {"label":"首批候选数","min":1,"max":6,"initial":3},
    predict: "和同条件精确结果相比，能命中多少个 ID？",
    answers: [
      "0",
      "1",
      "2",
      "3"
    ],
    hint: "分母用精确结果集大小，分子只数 ID 交集。补够行数不保证找齐最近邻。",
    boundary: "按 A 到 G 的顺序距离递增，租户只保留 B、D、E、G；前两组候选漏掉 D，第三组保留全部点。仅演示后过滤与补扫，不复刻索引迭代器。",
    code: [
      "truth = exact.filter(tenant).take(3)",
      "read first window; apply filter",
      "while iterative && short: read next",
      "recall = intersection.size / truth.size"
    ],
    run: function run(n, size, step) {
      const tenant=id=>'BDEG'.includes(id), truth=[...'ABCDEFG'].filter(tenant).slice(0,3);
      const stream=n===2?'ABCDEFG':'ABCEFG', result=[];
      let read=0;
      const state={'精确前三':truth,'已读候选':0,'通过过滤':'无','Recall@3':'待算'};
      step(0,'建立精确基线','精确扫描也限制同一租户，然后才取前三。',state);
      function consume() {
        const id=stream[read++];
        if (tenant(id)) result.push(id);
        state['已读候选']=read;
        state['通过过滤']=result.join(',') || '无';
      }
      while (read<size) consume();
      step(1,'过滤首批候选','索引返回的行还要通过租户条件。',state);
      while (n && result.length<3 && read<stream.length) {
        consume();
        step(2,'追加候选','补扫只能从近似候选流中继续取行。',state);
      }
      const hits=result.filter(id=>truth.includes(id)).length;
      state['Recall@3']=`${hits}/${truth.length}`;
      step(3,'计算 ID 交集','G 即使通过过滤，也不在真实前三名中。',state);
      return String(hits);
    }
  }
};
if (typeof module !== 'undefined') module.exports = scenes;
else mountSystemsLab('pgvector', scenes);
