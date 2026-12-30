'use strict';

// Positions are in a common SVG coordinate system. Each call records a fresh drawing.
function picture(nodes,edges,focus,kind='tree'){
  return {kind,nodes,edges,focus};
}

const engineering = {
  dfs:{
    name:'深度优先搜索',question:'构建工具怎样找出循环依赖？',options:['共享依赖','循环依赖','独立模块'],
    code:['进入模块，压栈标灰','逐个检查依赖','    灰色 → 报告环','    绿色 → 复用结果','    未访问 → 递归进入','出栈，标绿并构建'],
    cost:'每个模块只展开一次，每条依赖检查一次。邻接表耗时 O(V + E)，标记与调用栈占 O(V)。箭头指向依赖项。',
    run(option,emit){
      const adj={App:['UI','API'],UI:['Core'],API:option===2?[]:['Core'],Core:option===1?['UI']:[]};
      const stack=[],done=[],edges=Object.entries(adj).flatMap(([u,list])=>list.map(v=>[u,v]));
      const show=(line,key,act,why)=>{
        const nodes=[['App',220,30],['UI',90,114],['API',350,114],['Core',220,200]].map(([v,x,y])=>
          [v,x,y,v,done.includes(v)?'done':stack.includes(v)?'gray':'']);
        emit([],line,act,why,'调用栈　'+(stack.join(' → ')||'空'),'构建顺序　'+(done.join(' · ')||'待定'),[],[],picture(nodes,edges,key,'directed'));
      };
      function visit(u){
        stack.push(u);
        show(0,u,'进入 '+u,'灰色表示仍在处理。先完成它依赖的模块，才能构建它。');
        for(const v of adj[u]){
          show(1,u,u+' 依赖 '+v,'检查目标是否仍在当前调用栈里。');
          if(stack.includes(v)){
            show(2,v,'循环依赖',stack.slice(stack.indexOf(v)).concat(v).join(' → ')+'。谁也无法先完成，停止构建。');
            return false;
          }
          if(done.includes(v)) show(3,v,'复用 '+v,'这个模块已经构建完成，不必再走一次。');
          else if(!visit(v)) return false;
        }
        stack.pop();
        done.push(u);
        show(5,u,'构建 '+u,'依赖已经满足，返回上一层。');
        return true;
      }
      const ok=visit('App');
      return ['这次能完成构建吗？',['能','有环'],ok?'能':'有环','只有指向当前栈中节点的边才说明有环。'];
    }
  },
  bst:{
    name:'二叉搜索树',question:'同样五个订单号，查找为什么有快有慢？',options:['平衡 · 找 50','升序建树 · 找 50','缺失 · 找 35'],
    code:['p = 根','当 p 存在，比较目标与键','    相等 → 返回','    较小走左边，较大走右边','空指针 → 未找到'],
    cost:'最多比较树高对应的层数。平衡时 O(log n)，升序插入普通搜索树可能退化到 O(n)。一般二叉树没有左右有序的保证。',
    run(option,emit){
      const order=option===1?[10,20,30,40,50]:[30,20,40,10,50], target=option===2?35:50;
      const root={},nodes=[],edges=[],path=[];
      for(const key of order){
        let p=root,d=0;
        while(p.key){
          const side=key<p.key?'left':'right';
          if(!p[side]){edges.push([p.key,key]);p[side]={}}
          p=p[side];d++;
        }
        p.key=key;
        nodes.push([key,key*8-20,28+d*54,key]);
      }
      let p=root;
      const show=(line,act,why)=>emit([],line,act,why,'插入顺序　'+order.join(' → '),'比较 '+path.length+' 次',[],[],
        picture(nodes.map(n=>[...n,path.includes(n[0])?'done':'']),edges,p?.key));
      show(0,'目标 '+target,'左子树的键更小，右子树的键更大。先比较根。');
      while(p){
        path.push(p.key);
        if(p.key===target){show(2,'命中 '+target,'访问路径为 '+path.join(' → '));break}
        const left=target<p.key;
        show(3,left?'走左边':'走右边',target+(left?' < ':' > ')+p.key+'，另一边可以整体排除。');
        p=left?p.left:p.right;
      }
      if(!p) show(4,'没有找到','需要继续走的方向没有子节点。');
      return ['需要比较几次？',[1,2,3,5],path.length,'沿一条根到目标的路径数节点。'];
    }
  },
  btree:{
    name:'B 树',question:'PostgreSQL 查一段订单号，要访问几个索引页？',options:['跨页 · 18～42','点查 · 36','无匹配 · 31～34'],
    code:['根页定位下界所在子页','页内找首个 ≥ 下界的键','逐项读取，超过上界就停','页末沿右链继续','返回候选键'],
    cost:'先沿树高下降，再顺序扫匹配区间。这里计不同索引页，不计堆表回访。缓存命中时，访问页面未必需要读盘。',
    run(option,emit){
      const [lo,hi]=[[18,42],[36,36],[31,34]][option],pages=[[10,18,20],[30,36,38],[40,42,50]];
      const hits=[],visited=new Set(['root']);
      const show=(line,id,act,why)=>emit([],line,act,why,'['+lo+', '+hi+']　候选　'+(hits.join(' · ')||'空'),'访问 '+visited.size+' 页',[],[],
        picture([['root',240,36,'<30 | <40 | ≥40'],...pages.map((p,i)=>[i,86+i*154,154,p.join(' '),visited.has(i)?'done':''])],
          [['root',0],['root',1],['root',2],[0,1,'right'],[1,2,'right']],id,'pages'));
      show(0,'root','读取根页','分隔值 30、40 把订单号分成三个区间。先定位 '+lo+'，叶页只画出索引键。');
      let i=lo<30?0:lo<40?1:2;
      scan:for(let first=true;i<pages.length;i++,first=false){
        visited.add(i);
        show(first?1:3,i,first?'定位叶页':'沿右链到下一页',first?'跳过小于下界的键。':'当前叶页已读完，上界还没到，无需重走根页。');
        for(const key of pages[i]){
          if(key<lo)continue;
          if(key>hi){show(2,i,key+' 超过上界','后面的键只会更大，停止。');break scan}
          hits.push(key);
          show(2,i,'收下 '+key,'这个键落在闭区间内。真实查询还要检查行可见性。');
          if(key===hi) break scan;
        }
      }
      show(4,null,'扫描完成','共得到 '+hits.length+' 个候选键。图中每页三个键仅用于演示。');
      return ['根页也算在内，一共访问几页？',[1,2,3,4],visited.size,'从根下降一次，跨过几个叶页就再算几页。'];
    }
  },
  rbtree:{
    name:'红黑树',question:'GIN 建索引时，连续到来的词条怎样保持平衡？',options:['右旋','先左旋再右旋','叔节点为红','重复词条'],
    code:['按键插入红节点','若同键，合并行位置','父红且叔红 → 父叔黑，祖父红','内折 → 先旋转父节点','父变黑，祖父变红，旋转祖父','根染黑'],
    cost:'红黑树高度为 O(log n)。这里演示插入修复的左侧分支，右侧镜像。PostgreSQL GIN 批量构建在内存里归并键，图中省略黑色空叶。',
    run(option,emit){
      const keys=[[30,20,10],[30,10,20],[30,20,40,10],[30,20,20]][option];
      let root=null, rotations=0;
      const node=(key,red=true)=>({key,red,count:1,left:null,right:null});
      const show=(line,n,act,why)=>{
        const nodes=[],edges=[];
        function walk(p,d){
          if(!p)return;
          nodes.push([p.key,p.key*10-20,32+d*72,p.key+(p.count>1?'×'+p.count:''),p.red?'red':'black']);
          for(const child of [p.left,p.right]) if(child){edges.push([p.key,child.key]);walk(child,d+1)}
        }
        walk(root,0);
        emit([],line,act,why,'输入　'+keys.join(' → ')+'　·　橙圈为当前节点','旋转 '+rotations+' 次',[],[],picture(nodes,edges,n.key));
      };
      for(const k of keys){
        let p=root,parent=null;
        while(p&&p.key!==k){parent=p;p=k<p.key?p.left:p.right}
        if(p){p.count++;show(1,p,'合并相同词条','同一个键追加行位置，不增加树节点。');continue}
        p=node(k);
        if(!parent)root=p;
        else parent[k<parent.key?'left':'right']=p;
        show(0,p,'插入 '+k,parent?.red?'出现连续两个红节点，需要修复。':'新增红节点不会增加路径中的黑节点数。');
        // In these bounded examples the only possible grandparent is the root.
        if(parent?.red){
          if(root.right?.red){
            root.left.red=root.right.red=false;root.red=true;
            show(2,root,'父与叔一起变黑','祖父暂时变红，保持经过这一层的黑节点总数。');
          }else{
            if(parent.right===p){
              parent.right=p.left;p.left=parent;root.left=p;rotations++;
              show(3,p,'绕父节点左旋','把左右折线拉成左左直线，中序顺序保持不变。');
            }
            const pivot=root.left;
            root.left=pivot.right;pivot.right=root;
            root.red=true;pivot.red=false;root=pivot;rotations++;
            show(4,root,'换色并绕祖父右旋','中间大小的键成为新根，两侧各一个红孩子。');
          }
        }
        if(root.red){root.red=false;show(5,root,'根恢复黑色','每条根到空叶的路径同时增加一个黑节点。')}
      }
      return ['本轮总共旋转几次？',[0,1,2],rotations,'换色和合并相同键都不算旋转。'];
    }
  },
  skiplist:{
    name:'跳表',question:'Redis ZRANK 怎样跳过中间的成员？',options:['找 E','同分找 D','缺失 · X'],
    code:['字典查询成员分数','从最高层表头出发，rank = 0','下一项 ≤ 目标，前进并累加跨度','否则下降一层','返回 rank − 1'],
    cost:'跳表编码下，字典按成员取分数，跳表按分数、成员字节序排列。随机层高使查排名期望 O(log n)，最坏 O(n)。小集合可能用 listpack。',
    run(option,emit){
      const names='HABCDEF',scores=[0,10,20,30,30,40,50];
      const byName=new Map(Array.from(names,(key,i)=>[key,scores[i]]));
      const levels=[[0,1,2,3,4,5,6],[0,2,4,6],[0,4]],target=['E','D','X'][option],score=byName.get(target);
      const nodes=[],edges=[];
      levels.forEach((list,l)=>list.forEach((v,j)=>{
        const id=l+'-'+v;
        nodes.push([id,34+v*66,32+(2-l)*78,v?names[v]+scores[v]:'头']);
        if(j)edges.push([l+'-'+list[j-1],id,'span',v-list[j-1]]);
        if(l)edges.push([id,(l-1)+'-'+v,'down']);
      }));
      let rank=0,pos=0,l=2;
      const show=(line,act,why)=>emit([],line,act,why,'目标 '+target+'　累计跨度 '+rank,'层级 '+(l+1),[],[],picture(nodes,edges,l+'-'+pos,'skip'));
      show(0,'先查成员 '+target,'图中 A10 表示成员 A 得 10 分。连线上的数字是跨过的底层位置数。');
      if(score===undefined)show(0,'返回 nil','字典查不到成员，无需进入跳表。');
      else{
        show(1,'从最高层开始','相同分数按成员字节序排列，C 在 D 前面。');
        while(true){
          const next=levels[l].find(v=>v>pos);
          if(next!==undefined && (scores[next]<score || (scores[next]===score && names[next]<=target))){
            const span=next-pos;rank+=span;pos=next;
            show(2,'向右跳 '+span+' 位','按跨度累加排名，跨过多个成员也只走一次指针。');
            if(names[pos]===target)break;
          }else{
            l--;show(3,'下降一层','继续右跳会越过目标，改走更短的指针。');
          }
        }
        show(4,'ZRANK = '+(rank-1),'内部第 '+rank+' 位，命令从 0 开始计数。');
      }
      return ['命令返回什么？',[3,4,5,'nil'],score===undefined?'nil':rank-1,'先按分数升序，同分再看成员，首位编号是 0。'];
    }
  }
};

// Jobs are half-open intervals, already sorted by finish time.
function scheduling(weighted){
  return {
    name:weighted?'动态规划':'贪心算法',
    question:weighted?'维护窗口有限，怎样获得最大收益？':'同一台机器最多能做几个任务？',
    options:['长任务高收益','短任务高收益','首尾相接'],
    code:weighted?['按结束时间排序，dp[0] = 0','找到最后一个兼容任务 j','取 = 收益 + dp[j]','跳过 = dp[i−1]','dp[i] = max(取, 跳过)','返回保留的最优方案']:
      ['按结束时间排序','检查开始 ≥ 上次结束','    接受并更新结束时间','否则跳过','统计任务数'],
    cost:weighted?'按结束时间排好后，二分查找前驱，总时间 O(n log n)，表与回溯占 O(n)。':'排序 O(n log n)，扫描 O(n)。只保证数量最多，任务收益不同可以切到动态规划比较。',
    run(option,emit){
      const jobs=option===2?[[0,2,3],[2,4,4],[4,6,5]]:[[0,2,3],[2,4,4],[0,5,option===0?12:5],[4,6,3]];
      const letters='ABCD',dp=[0],picks=[[]];
      let end=0,chosen=[];
      const show=(line,i,act,why)=>emit([],line,act,why,weighted?'dp　'+dp.join(' · '):'已选　'+(chosen.map(k=>letters[k]).join(' · ')||'空'),
        '收益 '+chosen.reduce((s,k)=>s+jobs[k][2],0)+'　任务 '+chosen.length,[],[],{kind:'jobs',jobs,chosen:[...chosen],focus:i});
      show(0,-1,'按结束时间排好任务','横轴是小时数，条内为任务名和收益。结束时刻可以立刻开始下一项。');
      jobs.forEach(([start,finish,value],i)=>{
        if(!weighted){
          show(1,i,'检查 '+letters[i],'机器从 '+end+' 时起空闲，任务在 '+start+' 时开始。');
          if(start>=end){
            chosen.push(i);end=finish;
            show(2,i,'接受 '+letters[i],'最早结束的可选任务给后面留下最多时间。');
          }else show(3,i,'跳过 '+letters[i],'开始时间早于机器空闲时间。');
          return;
        }
        let lo=0,hi=i;
        while(lo<hi){
          const m=Math.floor((lo+hi)/2);
          if(jobs[m][1]<=start)lo=m+1;
          else hi=m;
        }
        const take=value+dp[lo],skip=dp[i];
        show(1,i,'考虑 '+letters[i],'前 '+lo+' 项在它开始时已结束。取它时只能接在这个前缀的最优解之后。');
        show(2,i,'取 '+letters[i]+' 可得 '+take,value+' + dp['+lo+'] = '+take+'。跳过则保留 '+skip+'。');
        chosen=take>skip?[...picks[lo],i]:picks[i];
        dp.push(Math.max(take,skip));picks.push(chosen);
        show(4,i,'写入 dp['+(i+1)+']','前 '+(i+1)+' 个任务的最大收益为 '+dp[i+1]+'。');
      });
      const result=weighted?dp.at(-1):chosen.length;
      show(weighted?5:4,-1,'执行 '+chosen.map(k=>letters[k]).join(' → '),weighted?'每步保留了收益更高的兼容方案。':'每次选最早结束的兼容任务，可以把任一最优方案的首项换成它，后续仍可执行。');
      return weighted?['最高总收益是多少？',[7,10,12,15],result,'每一轮都要比较选与不选。']:['最多执行几个任务？',[1,2,3,4],result,'先看结束时间，忽略收益。'];
    }
  };
}
engineering.greedy=scheduling(false);
engineering.dp=scheduling(true);
engineering.window={
  name:'滑动窗口',question:'接口最忙的连续几秒，合计来了多少请求？',options:['3 秒','2 秒','整个周期'],
  code:['sum = 0','加入右端的请求数','超过宽度则减去离开的格子','满窗时更新最大值','返回峰值'],
  cost:'每格进入一次、离开至多一次，总时间 O(n)。已有数组上额外 O(1)，实时流要保留最近 k 个计数，空间 O(k)。',
  run(option,emit){
    const a=[3,1,5,6,2,4],k=[3,2,6][option];
    let sum=0,best=0,start=0;
    const show=(line,active,act,why)=>emit(a,line,act,why,'宽度 '+k+' 秒　当前和 '+sum,'峰值 '+best,active,a.map((v,i)=>active.includes(i)?'':'out'));
    show(0,[],'每格代表一秒','只比较完整的连续窗口，不能跳过中间较小的数字。');
    for(let i=0;i<a.length;i++){
      const range=a.map((v,j)=>j).slice(Math.max(0,i-k+1),i+1);
      sum+=a[i];
      show(1,i>=k?[i-k,...range]:range,'加入 '+a[i],i>=k?'临时多了一格，先别更新峰值。':'先把窗口填满。');
      if(i>=k){sum-=a[i-k];show(2,range,'移出 '+a[i-k],'中间重叠的格子无需重新相加。')}
      if(i>=k-1){
        if(sum>best){best=sum;start=i-k+1}
        show(3,range,'比较完整窗口','截至目前最大请求数为 '+best+'。');
      }
    }
    show(4,Array.from({length:k},(_,i)=>start+i),'峰值 '+best,'高亮区间是请求总量最大的完整窗口。');
    return ['峰值是多少？',[11,12,13,21],best,'只累加连续且长度恰好的格子。'];
  }
};

function sorting(kind,name,code,cost){
  return {
    name,question:'把请求耗时从小到大排好，'+name+'比较几次？',
    options:['混合','已有序','逆序','重复值'],code,cost,
    run(option,emit){
      const a=[[4,1,5,2,3],[1,2,3,4,5],[5,4,3,2,1],[3,1,3,2,1]][option];
      let count=0,changes=0;
      const show=(line,active,act,why,state='单位 ms')=>emit(a,line,act,why,state,'键比较 '+count+' 次　写入 '+changes+' 次',active);
      function compare(i,j,why){
        count++;show(1,[i,j],'比较 '+a[i]+' 和 '+a[j],why);
        return a[i]-a[j];
      }
      function swap(i,j){
        if(i===j)return;
        [a[i],a[j]]=[a[j],a[i]];changes+=2;
        show(2,[i,j],'交换位置','两次数组写入，临时变量不计入。');
      }
      show(0,[],'读入耗时样本','只统计两个数据键之间的比较，循环条件不计。');
      if(kind==='bubble'){
        for(let end=a.length-1;end>0;end--){
          let changed=false;
          for(let i=0;i<end;i++)if(compare(i,i+1,'相邻逆序才交换。')>0){swap(i,i+1);changed=true}
          show(3,[end],'一轮结束',changed?'当前最大值已到达右端。':'没有发生交换，可以提前结束。');
          if(!changed)break;
        }
      }else if(kind==='selection'){
        for(let i=0;i<a.length-1;i++){
          let min=i;
          for(let j=i+1;j<a.length;j++)if(compare(j,min,'保留更小的候选。')<0)min=j;
          swap(i,min);show(3,[i],'固定下标 '+i,'左边的前缀已排好。');
        }
      }else if(kind==='quick'){
        function partition(l,r){
          if(l>=r)return;
          let p=l;
          show(0,[r],'基准 '+a[r],'只划分下标 '+l+' 到 '+r+'。');
          for(let j=l;j<r;j++)if(compare(j,r,'小于基准的值放到左区。')<0)swap(p++,j);
          swap(p,r);show(3,[p],'基准就位','两边独立递归，基准不再参与比较。');
          partition(l,p-1);partition(p+1,r);
        }
        partition(0,a.length-1);
      }else if(kind==='merge'){
        function merge(l,r){
          if(l>=r)return;
          const m=Math.floor((l+r)/2);
          merge(l,m);merge(m+1,r);
          let i=l,j=m+1;
          const buf=[];
          show(0,[l,m+1],'合并两个有序段','左段 '+l+'～'+m+'，右段 '+(m+1)+'～'+r+'。');
          while(i<=m||j<=r){
            buf.push(j>r||(i<=m&&compare(i,j,'相等时先取左段，保留先后顺序。')<=0)?a[i++]:a[j++]);
            show(2,[],'暂存较小的段首','一侧耗尽后，另一侧直接复制。','缓冲区　'+buf.join(' · '));
          }
          a.splice(l,buf.length,...buf);changes+=buf.length;
          show(3,buf.map((_,i)=>i+l),'写回有序段','写入次数只统计原数组。');
        }
        merge(0,a.length-1);
      }else{
        function sink(i,n){
          while(2*i+1<n){
            let j=2*i+1;
            if(j+1<n&&compare(j,j+1,'从两个孩子中选更大的。')<0)j++;
            if(compare(i,j,'父节点不小于最大孩子就停止下沉。')>=0)break;
            swap(i,j);i=j;
          }
        }
        for(let i=Math.floor(a.length/2)-1;i>=0;i--)sink(i,a.length);
        for(let n=a.length-1;n>0;n--){
          swap(0,n);show(3,[n],'最大值移到末端','剩余堆大小 '+n+'，从根向下修复。');sink(0,n);
        }
      }
      show(4,[],'排序完成','切换输入，比较有序和逆序时的成本。');
      return ['一共比较几次？',[...new Set([4,6,8,10,count])].sort((a,b)=>a-b),count,'每次对照两个键只计一次。'];
    }
  };
}
for(const [id,name,steps,cost] of [
  ['bubble','冒泡排序',['从左到右扫描','比较相邻项','逆序则交换','缩短右端，无交换则停'],'带提前退出，最好 O(n)，最坏 O(n²)。只交换严格逆序的相邻项，稳定。'],
  ['selection','选择排序',['从未排序区选最小值','比较候选与下一项','和区间首项交换','左端右移'],'固定比较 n(n−1)/2 次，至多 n−1 次交换。原地交换可能打乱相等项。'],
  ['quick','快速排序',['选择末项作基准','扫描并比较基准','交换到左区或放回基准','递归处理两边'],'随机排列且键互异时平均 O(n log n)。末项作基准遇有序输入会退化到 O(n²)，递归栈最坏 O(n)。'],
  ['merge','归并排序',['递归拆两半，再合并','比较两段首项','较小项进入缓冲区','整段写回'],'时间 O(n log n)，辅助数组 O(n)。同键先取左段可保持稳定，适合合并有序日志。'],
  ['heap','堆排序',['从最后一个父节点建大顶堆','比较左右孩子和父节点','交换下沉或移出堆顶','缩小堆并修复根'],'建堆 O(n)，全部取出 O(n log n)，迭代实现额外 O(1)。下标 i 的孩子是 2i+1 和 2i+2。']
]) engineering[id]=sorting(id,name,[...steps,'返回有序数组'],cost);

if(typeof module!=='undefined')module.exports=engineering;
