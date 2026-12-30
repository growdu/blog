'use strict';
const scenes = {
  init: {
    series:'L02',name:'寻找 PID 1 的程序',question:'根文件系统里缺了 /sbin/init，启动一定会中止吗？',
    options:['默认搜索','指定 init=/sbin/init'],control:{label:'按尝试顺序，前几个程序不可执行',min:0,max:4,initial:1},
    predict:'PID 1 最终执行什么？',answers:['/sbin/init','/etc/init','/bin/init','/bin/sh','panic'],hint:'显式指定 init= 失败时，不继续搜索默认候选。',
    boundary:'根文件系统已就绪，跳过 initramfs 的 /init，没有 CONFIG_DEFAULT_INIT。只考察能否成功 exec，不讨论程序后续退出。',
    code:['paths = explicit ? [init] : defaults','for path in paths: try exec','on success: enter userspace','no usable init: panic'],
    run(n, missing, step) {
      const paths=['/sbin/init','/etc/init','/bin/init','/bin/sh'].slice(0,n?1:4);
      const state={'PID':1,'待试程序':paths.join(' → '),'结果':'尚未执行'};
      step(0,'内核准备交给用户态',n?'命令行只指定了一个程序。':'逐个尝试默认路径。',state);
      for (const [i,path] of paths.entries()) {
        state['待试程序']=path;
        state['结果']=i<missing?'不可执行':'已装入';
        step(1,'尝试 '+path,'成功会替换当前任务的程序映像，PID 不变。',state);
        if (i>=missing) { step(2,'进入用户态','不再尝试后面的程序。',state); return path; }
      }
      state['结果']='panic';
      step(3,'启动中止','允许尝试的路径都失败了。',state);
      return 'panic';
    }
  },
  cow: {
    series:'L03',name:'写时复制',question:'子任务逐页写入，父任务能看到几个改动？',
    options:['fork 私有映射','clone 共享地址空间'],control:{label:'子任务写入的不同页数',min:0,max:6,initial:3},
    predict:'需要复制几张数据页？',answers:[0,1,2,3,4,5,6],hint:'共享同一地址空间与暂时共享物理页是两件事。',
    boundary:'六个已驻留的普通匿名私有页，父任务仍映射原页，子任务从第 0 页开始写。忽略页表本身、透明大页与其他开销。',
    code:['child = share_mm or copy_page_tables','if private: allocate and copy page','write child mapping','compare parent mappings'],
    run(n, writes, step) {
      const state={'数据页总数':6,'已复制':0,'子任务改动':0,'父任务可见改动':0};
      step(0,'创建子任务',n?'CLONE_VM 让两个任务使用同一份地址空间。':'两份页表仍指向相同的六个物理页。',state);
      for (let page=0;page<writes;page++) {
        if (!n) {
          state['数据页总数']++; state['已复制']++;
          step(1,`第 ${page} 页写保护缺页`,'原页仍有其他映射，为子任务复制一页。',state);
        }
        state['子任务改动']++;
        if (n) state['父任务可见改动']++;
        step(2,`写第 ${page} 页`,n?'父任务看到相同改动。':'父任务仍读原页。',state);
      }
      step(3,'核对页数','总页数只统计不同的物理页。',state);
      return state['已复制'];
    }
  },
  probe: {
    series:'L04',name:'延迟探测',question:'设备与驱动已经匹配，为什么还没有完成绑定？',
    options:['资源第二轮就绪','资源第四轮就绪','首次探测返回永久错误'],control:{label:'允许观察的探测轮数',min:1,max:5,initial:2},
    predict:'观察结束时处于哪种状态？',answers:['已绑定','等待重试','探测失败'],hint:'只有返回 -EPROBE_DEFER 才在这里进入延迟探测队列。',
    boundary:'仅一个候选驱动，匹配成功；每轮由外部事件触发一次重试。忽略超时、手工重绑和其他驱动。',
    code:['match(device, driver)','ret = probe()','if ret == -EPROBE_DEFER: queue','else: bind on success or stop'],
    run(n, rounds, step) {
      const state={'轮次':0,'返回值':'—','绑定状态':'匹配成功'};
      step(0,'总线完成匹配','匹配只选出候选驱动。',state);
      for (let i=1;i<=rounds;i++) {
        const defer=n!==2 && i<(n?4:2);
        state['轮次']=i; state['返回值']=defer?'-EPROBE_DEFER':n===2?'-ENODEV':0;
        step(1,'调用 probe',defer?'所需资源还没注册。':n===2?'驱动不接受该设备。':'资源已齐。',state);
        state['绑定状态']=defer?'等待重试':n===2?'探测失败':'已绑定';
        step(defer?2:3,state['绑定状态'],defer?'退出本次探测，等待后续触发。':'不再进入延迟队列。',state);
        if (!defer) break;
      }
      return state['绑定状态'];
    }
  },
  fence: {
    series:'L05',name:'GPU 作业依赖',question:'提交已经返回，GPU 作业何时才算完成？',
    options:['无外部依赖','前序 fence 在 3 ms 发信号'],control:{label:'提交后经过的时间（ms）',min:0,max:7,initial:3},
    predict:'观察时作业走到哪一步？',answers:['等依赖','执行中','已完成'],hint:'提交成功、具备执行条件、完成信号到达，是三个时间点。',
    boundary:'一个空闲引擎，一条必须等待完成的外部依赖。作业运行 3 ms，完成中断立即处理，不模拟抢占与超时。',
    code:['enqueue(job)','wait for dependency','dispatch and execute','signal finished fence'],
    run(n, now, step) {
      const ready=n?3:0;
      const state={'时间 ms':0,'作业':'已提交','完成 fence':'未触发'};
      step(0,'提交返回','用户态不必等到硬件跑完。',state);
      if (n) {
        state['时间 ms']=Math.min(ready,now); state['作业']='等依赖';
        step(1,'检查前序完成信号',now<ready?'前序尚未完成。':'到达依赖解除时刻。',state);
        if (now<ready) return state['作业'];
      }
      state['时间 ms']=ready; state['作业']='执行中';
      step(2,'下发到引擎',`还要运行 3 ms，预计 ${ready+3} ms 完成。`,state);
      const done=now>=ready+3;
      state['时间 ms']=now;
      if (done) { state['完成 fence']='已触发'; state['作业']='已完成'; }
      step(done?3:2,'检查完成信号',done?'硬件执行完毕，等待者可以继续。':'运行时间还不够。',state);
      return state['作业'];
    }
  },
  writeback: {
    series:'L06',name:'脏页回写',question:'四页 write 都成功，此刻断电能保住几页新内容？',
    options:['只等后台回写','另等 fsync 成功'],control:{label:'后台已持久化的页数',min:0,max:4,initial:1},
    predict:'恢复后有几页是新内容？',answers:[0,1,2,3,4],hint:'普通缓冲写返回时，数据可能只在页缓存里。',
    boundary:'覆盖已有文件的四个整页，按页顺序持久化。忽略元数据、撕裂写和设备缓存，未持久化的数据全部丢失。',
    code:['write 4 pages into cache','write back completed pages','if fsync: wait for remaining I/O','power loss; read durable pages'],
    run(n, count, step) {
      const state={'缓存中新页':4,'待写页':4,'持久化新页':0};
      step(0,'write 返回','现在读缓存能看到四页新数据。',state);
      state['待写页']-=count; state['持久化新页']+=count;
      step(1,'后台推进回写',`还有 ${4-count} 页未完成。`,state);
      if (n) {
        state['持久化新页']+=state['待写页']; state['待写页']=0;
        step(2,'fsync 成功返回','设备已确认剩余数据持久化。',state);
      }
      state['缓存中新页']=0; state['待写页']=0;
      step(3,'断电后重启','缓存内容丢失，从设备重新读取。',state);
      return state['持久化新页'];
    }
  },
  sequence: {
    series:'L07',name:'序号锁读快照',question:'读完两个字段时序号是偶数，能直接用吗？',
    options:['写入发生在两次读之间','写入发生在验证之后'],control:{label:'连续完成的写入次数',min:0,max:4,initial:1},
    predict:'第一次读取能否通过校验？',answers:['接受','重读'],hint:'结束时要和起始序号相同；只有偶数还不够。',
    boundary:'单写者，每次同时把 x、y 加一；读者从偶数开始，写者在两个观测点之间完成，不考虑回绕或指针生命周期。',
    code:['start = read_seqcount_begin(); read x','writer: seq++; update pair; seq++','read y','retry if seq != start'],
    run(n, writes, step) {
      const state={'起始序号':2,'当前序号':2,'内存 (x,y)':'0,0','读到 (x,y)':'0,—'};
      step(0,'先取 x','序号为偶数，可以开始读取。',state);
      function update() {
        state['当前序号']+=2*writes; state['内存 (x,y)']=`${writes},${writes}`;
        step(1,'写者完成更新',`每轮写入使序号增加 2，共 ${writes} 轮。`,state);
      }
      if (!n) update();
      state['读到 (x,y)']=`0,${n?0:writes}`;
      step(2,'再取 y','两个字段不是一次原子读取。',state);
      const retry=state['当前序号']!==state['起始序号'];
      step(3,'核对序号',retry?'序号变了，丢弃整份结果。':'本次读取未被写者打断。',state);
      if (n) update();
      return retry?'重读':'接受';
    }
  },
  eventfd: {
    series:'L08',name:'eventfd 计数',question:'通知累积了多次，一次 read 能取走几个？',
    options:['普通模式','EFD_SEMAPHORE'],control:{label:'写入 1 的次数',min:0,max:6,initial:3},
    predict:'第一次 read 后还可读吗？',answers:['仍可读','不再可读','首次即 EAGAIN'],hint:'普通读取取走整个计数；信号量模式每次只取一。',
    boundary:'初值 0，非阻塞，按 8 字节读写且只有一个读者，观察水平触发的可读条件。',
    code:['counter += writes','if counter == 0: EAGAIN','read = semaphore ? 1 : counter','counter -= read'],
    run(n, writes, step) {
      const state={'计数':writes,'读出':'—','可读':writes?'是':'否'};
      step(0,'汇总写入','写入的值累加，不保存独立的消息。',state);
      if (!writes) {
        state['读出']='EAGAIN'; step(1,'不能立即读取','空计数且没有阻塞等待。',state);
        return '首次即 EAGAIN';
      }
      state['读出']=n?1:writes;
      step(2,'确定返回值',n?'取一个单位。':'一次取走全部计数。',state);
      state['计数']-=state['读出']; state['可读']=state['计数']?'是':'否';
      step(3,'更新就绪状态','只要计数大于零仍可读。',state);
      return state['计数']?'仍可读':'不再可读';
    }
  },
  pids: {
    series:'L09',name:'分层任务配额',question:'子组 pids.current 还没到上限，fork 为什么失败？',
    options:['兄弟组有 1 个任务','兄弟组有 3 个任务'],control:{label:'子组已有任务数',min:1,max:5,initial:4},
    predict:'本次创建会发生什么？',answers:['成功','子组超限','父组超限'],hint:'一次创建会同时计入子组与祖先；任一超限都要撤回本次记账。',
    boundary:'cgroup v2，子组上限 5、父组上限 7，父组只有这两个子组。已有任务可能在调低上限后超过配额，不模拟其他资源限制。',
    code:['charge child','if child ≤ 5: charge parent','if a limit exceeded: roll back','else: keep charges'],
    run(n, current, step) {
      const parent=current+(n?3:1);
      const state={'子组 / 5':current,'父组 / 7':parent,'创建':'尚未开始'};
      step(0,'读取当前计数','父组包含兄弟组已有的任务。',state);
      state['子组 / 5']++;
      step(0,'子组试记一笔','恰好达到上限仍允许。',state);
      const childOK=state['子组 / 5']<=5;
      if (childOK) {
        state['父组 / 7']++;
        step(1,'检查父组','还要计入整棵子树。',state);
      }
      const ok=childOK && state['父组 / 7']<=7;
      if (!ok) { state['子组 / 5']=current; state['父组 / 7']=parent; }
      state['创建']=ok?'成功':childOK?'父组超限':'子组超限';
      step(ok?3:2,ok?'保留记账':'撤销记账',ok?'新增一个任务。':'返回 EAGAIN，原计数不变。',state);
      return state['创建'];
    }
  },
  watermark: {
    series:'L10',name:'回收水位',question:'空闲页已经高过 low，kswapd 还需要继续回收吗？',
    options:['后台原先休眠','后台正在回收'],control:{label:'可用于水位判断的空闲页',min:4,max:14,initial:10},
    predict:'按这次水位检查，后台该工作还是休眠？',answers:['工作','休眠'],hint:'分配路径看 low，正在回收的后台看 high，两个检查点不同。',
    boundary:'单 zone、order 0、无保留页与水位提升，low=8、high=12。只演示水位检查对后台的信号，不含直接回收、唤醒竞态及睡眠前重试。',
    code:['mark = running ? high : low','balanced = free > mark','wake or continue if not balanced'],
    run(n, free, step) {
      const mark=n?12:8;
      const state={'空闲页':free,'检查水位':mark,'通过检查':'待定','后台':n?'工作':'休眠'};
      step(0,'选择水位',n?'正在回收，检查是否达到停止条件。':'分配时检查是否需要唤醒后台。',state);
      state['通过检查']=free>mark?'是':'否';
      step(1,'比较可用页与水位','本例必须严格大于水位才算通过。',state);
      state['后台']=free>mark?'休眠':'工作';
      step(2,'更新后台状态','在两个水位之间，原先状态会影响结果。',state);
      return state['后台'];
    }
  },
  ept: {
    series:'L12',name:'两层地址转换',question:'客体页表已经找到物理页，CPU 能直接访问宿主内存吗？',
    options:['EPT 完整','EPT 缺少第 2 页','客体未映射第二页'],control:{label:'客体虚拟地址（KiB）',min:0,max:7,initial:4},
    predict:'最后一步是什么？',answers:['访问宿主页','客体缺页','EPT violation'],hint:'第一层缺映射由客体处理，第二层缺映射才在这里触发 EPT violation。',
    boundary:'4 KiB 页，页号从 0 开始，GVA 页 0、1 分别映到 GPA 页 5、2。忽略页表遍历本身的二次转换、权限与 TLB。',
    code:['vpn, offset = divmod(gva, 4)','gpn = guest[vpn] or #PF','hpn = EPT[gpn] or violation','hpa = 4 * hpn + offset'],
    run(n, address, step) {
      const vpn=Math.floor(address/4), offset=address%4;
      const state={'虚拟页':vpn,'偏移 KiB':offset,'客体物理页':'—','宿主物理页':'—','宿主地址 KiB':'—'};
      step(0,'拆分页号和偏移','两层转换都保留页内偏移。',state);
      if (n===2 && vpn===1) {
        step(1,'客体缺页','第一层找不到目标页。',state); return '客体缺页';
      }
      const gpn=[5,2][vpn]; state['客体物理页']=gpn;
      step(1,'查询客体页表','得到的仍然是客体视角的物理页号。',state);
      if (n===1 && gpn===2) {
        step(2,'EPT violation','客体映射存在，但第二层没有相应映射。',state); return 'EPT violation';
      }
      state['宿主物理页']=gpn===5?11:9;
      step(2,'查询第二层页表','得到宿主机的页号。',state);
      state['宿主地址 KiB']=4*state['宿主物理页']+offset;
      step(3,'拼回页内偏移','虚拟地址跨页，物理地址未必连续。',state);
      return '访问宿主页';
    }
  },
  tokens: {
    series:'L13',name:'令牌不足时',question:'令牌只够半个包，整形与限速丢弃有什么区别？',
    options:['TBF 排队整形','police 超限丢弃'],control:{label:'到包前空闲时间（ms）',min:0,max:10,initial:4},
    predict:'这个包到达时会怎样？',answers:['立即通过','排队等待','丢弃'],hint:'令牌不足时，整形器可以等待补充，配置为 drop 的监管动作直接丢弃。',
    boundary:'令牌初始耗尽，每 ms 补 100 B，上限 800 B。只来一个 600 B 包，队列有空间，不考虑峰值桶、头部开销和定时误差。',
    code:['credit = min(800, idle * 100)','if credit ≥ 600: consume','else if police: drop','else: wait for deficit and send'],
    run(n, idle, step) {
      const credit=Math.min(800,idle*100);
      const state={'令牌 B':credit,'等待 ms':0,'包':'刚到达'};
      step(0,'按时间补充令牌','超过桶容量的部分不会累积。',state);
      if (credit>=600) {
        state['令牌 B']-=600; state['包']='立即通过';
        step(1,'扣除包长','恰好够也能通过。',state);
      } else if (n) {
        state['包']='丢弃'; step(2,'执行超限动作','此处不保存待发包。',state);
      } else {
        state['包']='排队等待'; step(3,'先留在队列里',`缺少 ${600-credit} B。`,state);
        state['等待 ms']=(600-credit)/100; state['令牌 B']=0; state['包']='已发送';
        step(3,'补足后发送','新令牌和原余额刚好付清包长。',state);
        return '排队等待';
      }
      return state['包'];
    }
  }
};
if (typeof module !== 'undefined') module.exports = scenes;
else mountSystemsLab('linux-kernel',scenes);
