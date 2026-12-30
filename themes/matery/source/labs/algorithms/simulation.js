'use strict';

// One immutable snapshot per visible operation. Rewinding never reruns a partial operation.
const scenes = {
  array: {
    name:'数组插入', question:'插入 9，为什么从最后一格开始搬？', options:['中间 · 2','头部 · 0','尾部 · 5'],
    code:['j = n','while j > i:','    a[j] = a[j−1]','    j = j−1','a[i] = 9'],
    cost:'有空位时搬 n − i 次，头插 O(n)，尾插 O(1)。按下标读取只需一次定位。',
    run(option, emit) {
      const i = [2,0,5][option], a = [2,4,6,8,10,null];
      let j = 5;
      const show = (line,act,why) => emit(a,line,act,why,'目标 i = '+i+'　空位 j = '+j,'搬移 '+(5-j)+' 次',[j]);
      show(0,'给新元素留一个位置','下标从 0 开始。先看右端空位，若直接写入已占用的位置，原来的值就丢了。');
      while (j > i) {
        show(1,'空位还在目标右侧','把左邻的 '+a[j-1]+' 搬过来，其他元素的先后顺序保持不变。');
        a[j] = a[j-1];
        a[--j] = null;
        show(3,'空位左移一格','刚搬走的格子现在可以覆盖。虚线表示可写，即使旧值还留在内存里。');
      }
      a[i] = 9;
      show(4,'写入 9','下标 '+i+' 右边共有 '+(5-i)+' 个旧元素，每个恰好移动一次。');
      return ['需要搬几个旧元素？',[0,2,3,5],5-i,'只数原来位于目标下标及其右边的元素。'];
    }
  },
  order: {
    name:'栈与队列', question:'A、B、C 依次到达，谁先离开？', options:['栈 · 撤销操作','队列 · 打印任务'],
    code:['容器 = 空','依次从右端放入 A、B、C','当容器非空','    栈取右端，队列取左端','    记录取出的元素'],
    cost:'链式栈在头部操作，链式队列保留头尾指针，两者每次放入和取出都只改常数个指针，时间 O(1)。',
    run(queue,emit) {
      const a = [null,null,null], out = [];
      const show = (line,i,act,why) => emit(a,line,act,why,'取出顺序　'+(out.join(' → ')||'待观察'),'剩余 '+a.filter(Boolean).length+' 项',[i]);
      show(0,-1,'从空容器开始','把字母看成三个接连到来的任务。两种容器都从右边加入。');
      Array.from('ABC').forEach((v,i)=>{
        a[i]=v;
        show(1,i,'放入 '+v,queue?'新任务排在队尾，等待前面的任务完成。':'新操作盖在上一项上面，右端是栈顶。');
      });
      for (let n=0;n<3;n++) {
        const i=queue?n:2-n;
        show(3,i,'选择'+(queue?'队头':'栈顶'),queue?'左边最早到达的任务先打印。':'右边最近的一次修改先撤销。');
        out.push(a[i]);
        a[i]=null;
        show(4,i,'取出 '+out[n],n===2?'已经取空，再取之前要检查容器是否为空。':'其余任务留在原位。');
      }
      return ['第一个取出谁？',['A','B','C'],out[0],queue?'队列先进先出。':'栈后进先出。'];
    }
  },
  sort: {
    name:'插入排序', question:'同样五张牌，排好要搬多少次？', options:['乱序','逆序','已排序'],
    code:['第一张牌自成有序区','取出第 i 张牌 key','当左邻 > key','    左邻右移，空位左移','空位填入 key，继续下一轮'],
    cost:'搬移次数等于逆序对数。已排序时仍要检查 n − 1 次，时间 O(n)。逆序时搬 n(n − 1)/2 次，时间 O(n²)。',
    run(option,emit) {
      const a=[[2,5,8,4,6],[5,4,3,2,1],[1,2,3,4,5]][option];
      let moves=0, end=1;
      const show=(line,j,key,act,why)=>emit(a,line,act,why,'手中　'+key+'　·　本轮左侧共 '+end+' 张','搬移 '+moves+' 次',[j],a.map((v,i)=>i<end&&v!==null?'done':''));
      show(0,-1,'—','先看第一张','绿色是有序区。每轮取出紧挨着它的下一张牌。');
      for(let i=1;i<a.length;i++){
        let j=i;
        const key=a[j];
        a[j]=null;
        show(1,j,key,'拿起 '+key,'只和左侧有序区比较，右侧的牌暂时不用动。');
        while(j>0 && a[j-1]>key){
          show(2,j-1,key,a[j-1]+' 大于 '+key,'左邻比手中的牌大，需要给它让位。');
          a[j]=a[j-1];
          a[--j]=null;
          moves++;
          show(3,j,key,'向右搬一格','继续看新空位左边的牌。');
        }
        a[j]=key;
        end++;
        show(4,-1,'—','放回 '+key,(j?'左邻不大于手中的牌。':'已经到最左端。')+'前 '+end+' 张已有序。');
      }
      return ['总共右移几次？',[0,3,5,10],moves,'每一对前大后小的牌贡献一次右移。'];
    }
  },
  binary: {
    name:'二分查找', question:'目标不在表里，怎样确认没漏掉？', options:['缺失 · 7','命中 · 8','最左 · 2','最右 · 14'],
    code:['L = 0, R = n−1','while L ≤ R:','    m = floor((L+R)/2)','    相等则返回 m','    偏小则 L = m+1','    偏大则 R = m−1','返回未找到'],
    cost:'每次比较至少排除约一半候选，最多比较 ⌊log₂ n⌋ + 1 次（n ≥ 1）。要求数组有序，迭代只用 O(1) 额外空间。',
    run(option,emit) {
      const a=[2,4,6,8,10,12,14], x=[7,8,2,14][option];
      let l=0,r=a.length-1,count=0;
      const show=(line,m,act,why)=>emit(a,line,act,why,'目标 '+x+'　L = '+l+'　R = '+r,'比较 '+count+' 次',[m],a.map((_,i)=>i<l||i>r?'out':''));
      show(0,-1,'两端都算在内','目标如果存在，一定在亮着的区间里。');
      while(l<=r){
        const m=Math.floor((l+r)/2);
        count++;
        show(2,m,'比较中点 '+a[m]+' 和 '+x,'中点下标为 '+m+'。数组从小到大排列。');
        if(a[m]===x){
          show(3,m,'命中下标 '+m,'中点等于目标，可以直接返回。');
          break;
        }
        if(a[m]<x){
          l=m+1;
          show(4,-1,'排除中点和左侧','这些数都不超过 '+a[m]+'，小于目标。');
        }else{
          r=m-1;
          show(5,-1,'排除中点和右侧','这些数至少是 '+a[m]+'，大于目标。');
        }
      }
      if(l>r) show(6,-1,'没有找到','左端超过右端，候选区间为空。');
      return ['一共要比较几个中点？',[1,2,3,4],count,'每轮比较一个中点，灰色格子不再参与。'];
    }
  },
  hash: {
    name:'哈希冲突', question:'编号不同，算出同一个位置怎么办？', options:['连续冲突','绕回开头','重复编号'],
    code:['i = key % 7','最多检查 7 格','    空格则写入并结束','    相同则跳过并结束','    i = (i+1) % 7','没有空位则报告表满'],
    cost:'散列均匀、负载较低时平均 O(1)。连续冲突可能扫完整张表。支持删除时要区分已删除和从未使用。',
    run(option,emit) {
      const a=Array(7).fill(null), keys=[[10,17,24],[6,13,20],[10,17,10]][option];
      let probes=0, last;
      for(const key of keys){
        let i=key%7;
        const show=(line,act,why)=>emit(a,line,act,why,'输入 '+keys.join(' → ')+'　当前 '+key,'累计探测 '+probes+' 次',[i]);
        show(0,key+' % 7 = '+i,'余数只给出起点，接下来核对格子里的完整编号。');
        for(let n=0;n<a.length;n++){
          probes++;
          if(a[i]===null||a[i]===key){
            const same=a[i]===key;
            a[i]=key;
            last=i;
            show(same?3:2,same?'已经存在':'写入下标 '+i,same?'这是集合，相同编号只存一份。':'找到空格，本次插入结束。');
            break;
          }
          show(4,'和 '+a[i]+' 冲突','编号不同，继续检查下标 '+((i+1)%7)+'。');
          i=(i+1)%7;
        }
      }
      return ['最后一个编号存在哪个下标？',[0,1,3,4,5,6],last,'从余数开始，遇到空格或相同编号就停。'];
    }
  },
  bfs: {
    name:'广度优先搜索', question:'从 A 到 F，最少经过几条边？', options:['两路汇合','增加直达边','终点断开'],
    code:['标记 A 并入队','从队头取出 u','若到达 F，沿前驱回溯','逐个检查 u 的邻居 v','    已发现则跳过','    记录前驱，标记并入队','队列耗尽，无法到达'],
    cost:'邻接表中每个顶点最多入队一次，每条无向边检查至多两次。时间 O(V + E)，额外空间 O(V)。最少边数只在等权时保证路程最短。',
    run(option,emit) {
      const edges=['AB','AC','BD','CD','CE'];
      if(option!==2) edges.push('DF','EF');
      if(option===1) edges.push('AF');
      const q=['A'], parent={A:null}, path=[];
      const show=(line,v,act,why)=>emit([],line,act,why,'队头 → '+(q.join(' · ')||'空'),'已发现 '+Object.keys(parent).length+' / 6',[v],[],{edges,seen:Object.keys(parent),path:[...path]});
      show(0,'A','起点先入队','每条线都能双向通行，走一条边算一步。绿色点已经登记，橙色点正在处理。');
      while(q.length){
        const u=q.shift();
        show(1,u,'取出 '+u,'按发现先后取出，近处的站先处理。');
        if(u==='F'){
          for(let p=u;p;p=parent[p]) path.unshift(p);
          show(2,'F',path.join(' → '),'从 F 沿前驱倒走再反转，共 '+(path.length-1)+' 条边。');
          break;
        }
        for(const edge of edges){
          if(!edge.includes(u)) continue;
          const v=edge.replace(u,'');
          if(v in parent) show(4,v,u+' → '+v+'，跳过','已经登记过 '+v+'，重复入队只会多走一遍。');
          else{
            parent[v]=u;
            q.push(v);
            show(5,v,'发现 '+v+'，排到队尾','记下 '+v+' 的前驱 '+u+'。下次再遇到它就可以跳过。');
          }
        }
      }
      if(!path.length) show(6,'','终点不可达','所有能到达的站都处理完了，仍然没有发现 F。');
      return ['最少需要几条边？',[1,2,3,'不可达'],path.length?path.length-1:'不可达','队列按距离逐层展开。'];
    }
  }
};

Object.assign(scenes,typeof module==="undefined"?engineering:require("./engineering"));

function simulate(id,option){
  const frames=[];
  const quiz=scenes[id].run(option,(a,line,action,reason,state,metric,active,marks=[],graph)=>{
    frames.push({a:[...a],line,action,reason,state,metric,active,marks,graph});
  });
  return {frames,quiz};
}
if(typeof module!=='undefined') module.exports={scenes,simulate};
