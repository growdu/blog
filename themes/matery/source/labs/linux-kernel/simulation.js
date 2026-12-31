'use strict';
// 由 tools/build-lab-scenes.cjs 从 scenes/ 聚合生成，请勿手改。
const scenes = {
  map: {
    series: "L01",
    name: "符号在不在内核里",
    question: "源码里搜到的函数，一定能在运行的内核里断到吗？",
    options: [
      "CONFIG_EXT4_FS=y",
      "CONFIG_EXT4_FS=m",
      "CONFIG_EXT4_FS=n"
    ],
    control: {"label":"ext4.ko 是否已 insmod","min":0,"max":1,"initial":1,"step":1},
    predict: "ext4_file_write_iter 最终在哪？",
    answers: [
      "在 vmlinux 里",
      "在已加载的 ext4.ko 里",
      "在 ext4.ko 里但没加载",
      "连 ext4.ko 都不生成"
    ],
    hint: "Makefile 里那一行 obj-$(CONFIG_EXT4_FS) 决定它编不编、编成什么。",
    boundary: "假定 CONFIG_KALLSYMS=y，只跟踪 ext4_file_write_iter 一个符号；不看 CONFIG_KALLSYMS_ALL 与 kptr_restrict 对地址列的影响，也不讨论模块依赖、版本校验和 modprobe 的加载失败原因。",
    code: [
      "rg -n ext4_file_write_iter fs/ext4/file.c",
      "obj-$(CONFIG_EXT4_FS) += ext4.o",
      "insmod ext4.ko（只有 m 才生成了这个文件）",
      "cat /proc/kallsyms | grep ext4_file_write_iter",
      "gdb 里 b ext4_file_write_iter"
    ],
    run: function run(n, loaded, step) {
      const state={'源码里有定义':'是','编译产物':'—','lsmod 里的 ext4':'—','kallsyms 那一行':'—','能断到吗':'—'};
      step(0,'在源码树里搜到定义','rg 不看 CONFIG，函数就在 fs/ext4/file.c:785。',state);
      state['编译产物']=['ext4.o 链进 vmlinux','ext4.ko','不编译'][n];
      step(1,'读 fs/ext4/Makefile 那一行','obj-$(CONFIG_EXT4_FS) += ext4.o 决定它编不编、编成什么。',state);
      if (n===0) {
        state['lsmod 里的 ext4']='没有这一行';
        step(2,'试着 insmod','y 没有生成 .ko，insmod 无从下手。',state);
        state['kallsyms 那一行']='有，不带 [ext4]'; state['能断到吗']='能';
        step(3,'在 /proc/kallsyms 里查这个符号','built-in 符号来自内核自己的符号表，行尾不带方括号。',state);
        step(4,'在 gdb 里下断点','符号地址已知，断点能命中。',state);
        return '在 vmlinux 里';
      }
      if (n===1 && loaded) {
        state['lsmod 里的 ext4']='ext4 Live';
        step(2,'insmod ext4.ko','m 才生成了这个文件，加载后 /proc/modules 多一行。',state);
        state['kallsyms 那一行']='有，带 [ext4]'; state['能断到吗']='能';
        step(3,'在 /proc/kallsyms 里查这个符号','模块符号由 module_get_kallsym 现取，行尾带模块名。',state);
        step(4,'在 gdb 里下断点','模块已加载，地址已知。',state);
        return '在已加载的 ext4.ko 里';
      }
      state['lsmod 里的 ext4']='没有这一行';
      step(2,n===1?'没有 insmod':'试着 insmod',n===1?'.ko 躺在磁盘上，但没进内核。':'这个目录不参与编译，磁盘上也没有 ext4.ko。',state);
      state['kallsyms 那一行']='没有这一行'; state['能断到吗']='不能';
      step(3,'在 /proc/kallsyms 里查这个符号',n===1?'模块没加载，符号表里查不到它。':'内核里没有这个符号。',state);
      step(4,'在 gdb 里下断点',n===1?'gdb 只在 vmlinux 的符号里找它，找不到。':'源码里有、运行的内核里没有，断点无从下起。',state);
      return n===1?'在 ext4.ko 里但没加载':'连 ext4.ko 都不生成';
    }
  },
  init: {
    series: "L02",
    name: "寻找 PID 1 的程序",
    question: "根文件系统里缺了 /sbin/init，启动一定会中止吗？",
    options: [
      "默认搜索",
      "指定 init=/sbin/init"
    ],
    control: {"label":"按尝试顺序，前几个程序不可执行","min":0,"max":4,"initial":1},
    predict: "PID 1 最终执行什么？",
    answers: [
      "/sbin/init",
      "/etc/init",
      "/bin/init",
      "/bin/sh",
      "panic"
    ],
    hint: "显式指定 init= 失败时，不继续搜索默认候选。",
    boundary: "根文件系统已就绪，跳过 initramfs 的 /init，没有 CONFIG_DEFAULT_INIT。只考察能否成功 exec，不讨论程序后续退出。",
    code: [
      "paths = explicit ? [init] : defaults",
      "for path in paths: try exec",
      "on success: enter userspace",
      "no usable init: panic"
    ],
    run: function run(n, missing, step) {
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
  syscall: {
    series: "L02",
    name: "系统调用号分发",
    question: "一个系统调用号越界了，内核还会再试别的表吗？",
    options: [
      "普通 64 位号",
      "带 x32 位的号",
      "带 x32 位、x32 ABI 未编入"
    ],
    control: {"label":"系统调用号（带 x32 位时另加 0x40000000）","min":0,"max":600,"initial":1,"step":1},
    predict: "这个号最后由谁分发？",
    answers: [
      "x64_sys_call",
      "x32_sys_call",
      "直接写 -ENOSYS"
    ],
    hint: "x64 只认小于 473 的号；带 x32 位的号要先减去 0x40000000，再和 548 比。",
    boundary: "只演示 do_syscall_64 里按号范围的三次判断，号由入口汇编按 int 符号扩展后传进来。不模拟 seccomp、ptrace 改号、入口的栈随机化，也不讨论 nr == -1 时不改写 ax 的历史特例。第三分支假定内核没编 CONFIG_X86_X32_ABI。",
    code: [
      "do_syscall_64(regs, nr)",
      "if nr < NR_syscalls: ax = x64_sys_call(regs, nr)",
      "if nr - __X32_SYSCALL_BIT < X32_NR_syscalls: ax = x32_sys_call(regs, nr)",
      "else: ax = -ENOSYS",
      "switch (nr) 里没有这一行 → ni_syscall"
    ],
    run: function run(n, value, step) {
      const nr=n?0x40000000+value:value;
      const x64ok=nr<473;
      const x32ok=n!==2&&nr>=0x40000000&&nr-0x40000000<548;
      const inX64=value<=336||(value>=424&&value<=472);
      const inX32=inX64||(value>=512&&value<=547);
      const state={'号 nr':nr,'x64 范围':'—','x32 范围':'—','分发到':'—','regs->ax':'-ENOSYS（入口预置）'};
      step(0,'进入 do_syscall_64','入口汇编把号按 int 符号扩展后放进 rsi，当第二个参数传进来。',state);
      state['x64 范围']=x64ok?'通过':'不通过';
      step(1,'先按 x64 范围判断','NR_syscalls 是 473，号必须小于它。',state);
      if (x64ok) {
        state['分发到']='x64_sys_call'; state['regs->ax']=inX64?'由实现写回':'-ENOSYS（ni_syscall）';
        step(4,'交给 x64_sys_call 的 switch',inX64?'syscall_64.tbl 里有这一行，按号跳到对应实现。':'号在范围内，但 337~423 是空号，switch 的 default 落到 ni_syscall。',state);
        return 'x64_sys_call';
      }
      state['x32 范围']=x32ok?'通过':'不通过';
      step(2,'再按 x32 范围判断',n===2?'内核没编 x32 ABI，do_syscall_x32 直接返回 false。':'先减去 __X32_SYSCALL_BIT = 0x40000000，再和 548 比。',state);
      if (x32ok) {
        state['分发到']='x32_sys_call'; state['regs->ax']=inX32?'由实现写回':'-ENOSYS（ni_syscall）';
        step(4,'交给 x32_sys_call 的 switch',inX32?'syscalls_x32.h 里有这一行，按号跳转。':'这个号在 x32 表里是空号，default 落到 ni_syscall。',state);
        return 'x32_sys_call';
      }
      state['分发到']='不分发'; state['regs->ax']='-ENOSYS';
      step(3,'两个范围都不认','号不是 -1，所以直接改写 regs->ax。',state);
      return '直接写 -ENOSYS';
    }
  },
  cow: {
    series: "L03",
    name: "写时复制",
    question: "子任务逐页写入，父任务能看到几个改动？",
    options: [
      "fork 私有映射",
      "clone 共享地址空间"
    ],
    control: {"label":"子任务写入的不同页数","min":0,"max":6,"initial":3},
    predict: "需要复制几张数据页？",
    answers: [
      0,
      1,
      2,
      3,
      4,
      5,
      6
    ],
    hint: "共享同一地址空间与暂时共享物理页是两件事。",
    boundary: "六个已驻留的普通匿名私有页，父任务仍映射原页，子任务从第 0 页开始写。忽略页表本身、透明大页与其他开销。",
    code: [
      "child = share_mm or copy_page_tables",
      "if private: allocate and copy page",
      "write child mapping",
      "compare parent mappings"
    ],
    run: function run(n, writes, step) {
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
  fault: {
    series: "L03",
    name: "缺页分派",
    question: "同一个从未访问过的地址，缺页会落到哪一步？",
    options: [
      "读匿名页",
      "写匿名页",
      "读文件映射页"
    ],
    predict: "这次缺页之后，PTE 指向哪个物理页？",
    answers: [
      "零页",
      "新分配的匿名页",
      "页缓存里的文件页"
    ],
    hint: "读匿名页只映射零页，写匿名页才向页分配器要新页，读文件映射页拿的是页缓存里的页。",
    boundary: "一个从未访问过的地址，4 KiB 页、4 级页表，只处理单页。私有映射，不含 swap、NUMA 提示、userfaultfd、透明大页、do_fault_around 的预映射与磁盘读；写只读映射的复制留给「写时复制」场景。",
    code: [
      "do_user_addr_fault：按 error_code 记下读写标志",
      "__handle_mm_fault：逐级补页表",
      "if (!vmf->pte) return do_pte_missing(vmf)",
      "vma_is_anonymous(vma) ? do_anonymous_page : do_fault",
      "读匿名 → 映射零页；写匿名 → alloc_anon_folio",
      "do_fault → do_read_fault → filemap_fault",
      "set_pte_at：PTE 指向物理页，指令重试"
    ],
    run: function run(n, value, step) {
      const state={'访问方式':n===1?'写':'读','VMA':n===2?'文件映射':'匿名','PTE':'不存在','分派到':'待定','指向':'—'};
      step(0,'CPU 触发缺页异常',n===1?'error_code 带 X86_PF_WRITE，flags 里加上 FAULT_FLAG_WRITE。':'没有写标志，按读访问处理。',state);
      state['PTE']='仍为空';
      step(1,'逐级补页表','__handle_mm_fault 把 PGD 到 PTE 这一路建出来。',state);
      state['分派到']='do_pte_missing';
      step(2,'handle_pte_fault 判定','vmf->pte 为 NULL，PTE 这一级还没有表项。',state);
      state['分派到']=n===2?'do_fault':'do_anonymous_page';
      step(3,'do_pte_missing 看 VMA',n===2?'VMA 带 vm_ops，不是匿名映射。':'VMA 没有 vm_ops，vma_is_anonymous 成立。',state);
      if (n===2) {
        state['PTE']='页缓存页'; state['指向']='页缓存里的文件页';
        step(5,'do_fault 走读分支','不是写访问，落到 do_read_fault，由 filemap_fault 取页缓存里的文件页。',state);
      } else if (n===1) {
        state['PTE']='新匿名页'; state['指向']='新分配的匿名页';
        step(4,'分配新页','写访问不能给零页，alloc_anon_folio 向页分配器要一张清零的页。',state);
      } else {
        state['PTE']='零页（只读）'; state['指向']='零页';
        step(4,'映射零页','读访问不找页分配器，映射到全局零页。',state);
      }
      step(6,'PTE 生效，指令重试',n===0?'读到的是全 0，物理页一张都没分。':'映射建好，CPU 重新执行这条指令。',state);
      return state['指向'];
    }
  },
  probe: {
    series: "L04",
    name: "延迟探测",
    question: "设备与驱动已经匹配，为什么还没有完成绑定？",
    options: [
      "资源第二轮就绪",
      "资源第四轮就绪",
      "首次探测返回永久错误"
    ],
    control: {"label":"允许观察的探测轮数","min":1,"max":5,"initial":2},
    predict: "观察结束时处于哪种状态？",
    answers: [
      "已绑定",
      "等待重试",
      "探测失败"
    ],
    hint: "只有返回 -EPROBE_DEFER 才在这里进入延迟探测队列。",
    boundary: "仅一个候选驱动，匹配成功；每轮由外部事件触发一次重试。忽略超时、手工重绑和其他驱动。",
    code: [
      "match(device, driver)",
      "ret = probe()",
      "if ret == -EPROBE_DEFER: queue",
      "else: bind on success or stop"
    ],
    run: function run(n, rounds, step) {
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
  chrdev: {
    series: "L04",
    name: "设备号到 fops",
    question: "open 一个字符设备节点，内核怎么从设备号找到驱动的 file_operations？",
    options: [
      "号段已 cdev_add",
      "只登记号段、没 cdev_add",
      "同 major 另有一个 cdev"
    ],
    control: {"label":"次设备号","min":0,"max":5,"initial":1},
    predict: "这次 open 拿到的是哪份 file_operations？",
    answers: [
      "驱动 A 的 fops",
      "驱动 B 的 fops",
      "-ENXIO"
    ],
    hint: "号段表和 cdev_map 是两张表：/proc/devices 里有名字只说明号段登记了，open 还得在 cdev_map 里查到 cdev。",
    boundary: "major 固定为 240。驱动 A 用 cdev_add 登记 minor 0–3；第三个分支里驱动 B 另登记 minor 4–5，两段不重叠。只模拟一次 open：inode 上已缓存 i_cdev 时不再查 cdev_map、cdev_del 之后已打开的文件仍可用、号段重叠时窄段优先，都不模拟。",
    code: [
      "major, minor = MAJOR/MINOR(inode->i_rdev)",
      "p = kobj_lookup(cdev_map, dev, &idx)",
      "if !p: base_probe → request_module; return -ENXIO",
      "exact_lock: cdev_get(p) → try_module_get(owner)",
      "fops = fops_get(p->ops); replace_fops(filp, fops)",
      "if filp->f_op->open: call it"
    ],
    run: function run(n, minor, step) {
      const state={'设备号':'240:'+minor,'命中登记':'—','段内偏移':'—','fops':'def_chr_fops'};
      step(0,'取出设备号','字符设备节点的 i_rdev 由 init_special_inode 填好，MAJOR/MINOR 拆出主次号。',state);
      const hit=n===1?null:(minor<=3?['驱动 A（minor 0–3）',0,'驱动 A 的 fops']:(n===2?['驱动 B（minor 4–5）',4,'驱动 B 的 fops']:null));
      if (!hit) {
        state['命中登记']=n===1?'cdev_map 里没有 cdev':'没有覆盖这个次设备号';
        step(1,'在 cdev_map 里查','按 MAJOR%255 定位桶，桶内跳过不覆盖该设备号的登记。',state);
        state['命中登记']='base_probe'; state['fops']='无，返回 -ENXIO';
        step(2,'base_probe 兜底','base_probe 用 char-major-主-次 尝试自动加载模块，仍然返回 NULL；chrdev_open 拿不到 cdev 就返回 -ENXIO。',state);
        return '-ENXIO';
      }
      state['命中登记']=hit[0];
      step(1,'在 cdev_map 里查','按 MAJOR%255 定位桶，桶内跳过不覆盖该设备号的登记。',state);
      state['段内偏移']=String(minor-hit[1]);
      step(1,'算出段内偏移','索引等于设备号减去这段登记的起始号；chrdev_open 拿到后并不使用它。',state);
      state['fops']=hit[2];
      step(3,'给 cdev 加引用','exact_lock 调 cdev_get：先 try_module_get(owner)，再取 kobject 引用。',state);
      step(4,'换上驱动的 fops','fops_get 里是 try_module_get(fops->owner)，replace_fops 替掉 def_chr_fops。',state);
      step(5,'调用驱动的 open','file_operations 里有 open 才调，没有就直接成功。',state);
      return hit[2];
    }
  },
  fence: {
    series: "L05",
    name: "GPU 作业依赖",
    question: "提交已经返回，GPU 作业何时才算完成？",
    options: [
      "无外部依赖",
      "前序 fence 在 3 ms 发信号"
    ],
    control: {"label":"提交后经过的时间（ms）","min":0,"max":7,"initial":3},
    predict: "观察时作业走到哪一步？",
    answers: [
      "等依赖",
      "执行中",
      "已完成"
    ],
    hint: "提交成功、具备执行条件、完成信号到达，是三个时间点。",
    boundary: "一个空闲引擎，一条必须等待完成的外部依赖。作业运行 3 ms，完成中断立即处理，不模拟抢占与超时。",
    code: [
      "enqueue(job)",
      "wait for dependency",
      "dispatch and execute",
      "signal finished fence"
    ],
    run: function run(n, now, step) {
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
  bar: {
    series: "L05",
    name: "BAR 窗口背后是什么",
    question: "CPU 访问同一段 BAR 地址，落点是显存还是寄存器？",
    options: [
      "BAR0 显存孔径",
      "BAR2 门铃窗口",
      "BAR5 寄存器窗口"
    ],
    control: {"label":"访问偏移（dword）","min":0,"max":12,"initial":4},
    predict: "这次访问最后落到哪里？",
    answers: [
      "显存（VRAM）",
      "显存里的门铃区",
      "GPU 寄存器",
      "BAR5 里的间接寄存器对"
    ],
    hint: "BAR 只是窗口：背后是显存、门铃区还是寄存器只有驱动知道；偏移超出寄存器窗口长度时改走间接寄存器对。",
    boundary: "把三个窗口缩到能演示偏移检查：BAR0、BAR2 各 64 字节，BAR5 只有 32 字节（真实 BAR5 是 2 MB）。只走 amdgpu_device_rreg/wreg 的两条分支，不模拟 SR-IOV 的 KIQ 路径、D3cold 下读全 1、posted write 与 wmb/rmb、IP 块的段内偏移表和用户态 mmap。",
    code: [
      "start,len,flags = pci_resource_*(dev, bar)",
      "kaddr = ioremap_wc(aper) | doorbell.cpu_addr | ioremap(rmmio)",
      "access = 写孔径 | writel(门铃) | readl/writel(rmmio + reg*4)",
      "if reg*4 >= rmmio_size: 改走 index/data 间接访问",
      "device answers: VRAM | 门铃区 | 寄存器"
    ],
    run: function run(n, reg, step) {
      const off=reg*4;
      const state={'BAR 号':['BAR0','BAR2','BAR5'][n],'映射':['ioremap_wc（写合并）','doorbell.cpu_addr（不可缓存）','ioremap（UC_MINUS）'][n],
        '偏移 B':off,'走的路径':'—','落点':'—'};
      step(0,'读这段 BAR 的资源','起止地址与标志位都取自 dev->resource[bar]，BAR 自己读不出窗口后面是什么。',state);
      step(1,'映射进内核地址空间',['孔径按写合并映射，适合大块顺序读写。','门铃槽位的内核地址来自显存里申请的 BO。','整块寄存器窗口只映射一次，各 IP 块只记段内偏移。'][n],state);
      if (n===2 && off>=32) {
        state['走的路径']='index/data 间接访问';
        step(3,'偏移超出寄存器窗口','reg*4 = '+off+' 不小于窗口长度 32，改走 amdgpu_reg_pcie_rd32。',state);
        state['落点']='BAR5 里的间接寄存器对';
        step(4,'窗口后面应答','间接访问仍然经由 BAR5 的映射：先写 index 再读 data。',state);
        return 'BAR5 里的间接寄存器对';
      }
      state['走的路径']=['直接访问孔径','writel 门铃槽位','readl(rmmio + '+off+')'][n];
      step(2,'按映射属性访问',['孔径是可预取的，读没有副作用。','门铃不可缓存，多写一次就是多投递一次任务。','寄存器有副作用，访问必须走 readl/writel。'][n],state);
      state['落点']=['显存（VRAM）','显存里的门铃区','GPU 寄存器'][n];
      step(4,'窗口后面应答',['孔径只是通往 VRAM 的一个窗口。','门铃区是显存里划出的一块，BAR2 只是开在上面的窗口。','这段窗口背后是 GPU 的寄存器。'][n],state);
      return state['落点'];
    }
  },
  writeback: {
    series: "L06",
    name: "脏页回写",
    question: "四页 write 都成功，此刻断电能保住几页新内容？",
    options: [
      "只等后台回写",
      "另等 fsync 成功"
    ],
    control: {"label":"后台已持久化的页数","min":0,"max":4,"initial":1},
    predict: "恢复后有几页是新内容？",
    answers: [
      0,
      1,
      2,
      3,
      4
    ],
    hint: "普通缓冲写返回时，数据可能只在页缓存里。",
    boundary: "覆盖已有文件的四个整页，按页顺序持久化。忽略元数据、撕裂写和设备缓存，未持久化的数据全部丢失。",
    code: [
      "write 4 pages into cache",
      "write back completed pages",
      "if fsync: wait for remaining I/O",
      "power loss; read durable pages"
    ],
    run: function run(n, count, step) {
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
  lookup: {
    series: "L06",
    name: "dentry 缓存命中",
    question: "同一个路径再 open 一次，一定不用问文件系统吗？",
    options: [
      "文件存在",
      "文件不存在",
      "缓存条目要重验证"
    ],
    control: {"label":"这是第几次 open 这个路径","min":1,"max":2,"initial":2},
    predict: "这次 open 的结果是什么？",
    answers: [
      "打开成功",
      "ENOENT"
    ],
    hint: "负 dentry 也在 dcache 里；命中它同样不问文件系统，只是结果变成 -ENOENT。",
    boundary: "只看最后一段名字，不带 O_CREAT；文件系统是 ext4（没有 atomic_open，本地 dentry 不做重验证）。第三种情况假设 d_revalidate 返回 0。不模拟符号链接、挂载点切换、并发 rename 与 dentry 回收。",
    code: [
      "dentry = __d_lookup_rcu(parent, name)",
      "if !dentry: d_alloc_parallel + i_op->lookup",
      "if d_revalidate == 0: d_invalidate, redo",
      "d_add(dentry, inode)   # 挂进 dcache",
      "if !dentry->d_inode: return -ENOENT"
    ],
    run: function run(n, times, step) {
      const state={'dcache 命中':'否','重验证':'不需要','问文件系统':'否','d_inode':'—','结果':'—'};
      const cached=times===2, has=n!==1;
      if (!cached) {
        step(0,'查 dcache','第一次 open，这个名字还没进哈希表。',state);
        state['问文件系统']='是'; state['d_inode']=has?'有':'无';
        step(1,'问 ext4_lookup',has?'读目录块，找到 inode。':'读目录块也没找到，dentry 留空。',state);
        state['dcache 命中']=has?'是（已挂上）':'是（负 dentry）';
        step(3,'挂进 dcache','d_splice_alias 在 lookup 内部完成这一步。',state);
      } else {
        state['dcache 命中']=has?'是':'是（负 dentry）'; state['d_inode']=has?'有':'无';
        if (n===2) state['重验证']='要';
        step(0,'查 dcache','名字已经在哈希表里，不必问文件系统。',state);
        if (n===2) {
          state['重验证']='失败 → 作废'; state['dcache 命中']='否（已作废）'; state['d_inode']='—';
          step(2,'d_revalidate 返回 0','d_invalidate 把它从哈希表摘掉，退回慢路径。',state);
          state['问文件系统']='是'; state['d_inode']='有';
          step(1,'问 ext4_lookup','重新读目录块，确认它还在。',state);
          state['dcache 命中']='是（重新挂上）';
          step(3,'挂回 dcache','d_splice_alias 在 lookup 内部完成这一步。',state);
        }
      }
      state['结果']=has?'打开成功':'ENOENT';
      step(4,has?'打开文件':'返回 -ENOENT',has?'d_inode 存在，may_open 放行。':(cached?'命中负 dentry，step_into 直接返回 -ENOENT。':'inode 为空，may_open 返回 -ENOENT。'),state);
      return state['结果'];
    }
  },
  sequence: {
    series: "L07",
    name: "序号锁读快照",
    question: "读完两个字段时序号是偶数，能直接用吗？",
    options: [
      "写入发生在两次读之间",
      "写入发生在验证之后"
    ],
    control: {"label":"连续完成的写入次数","min":0,"max":4,"initial":1},
    predict: "第一次读取能否通过校验？",
    answers: [
      "接受",
      "重读"
    ],
    hint: "结束时要和起始序号相同；只有偶数还不够。",
    boundary: "单写者，每次同时把 x、y 加一；读者从偶数开始，写者在两个观测点之间完成，不考虑回绕或指针生命周期。",
    code: [
      "start = read_seqcount_begin(); read x",
      "writer: seq++; update pair; seq++",
      "read y",
      "retry if seq != start"
    ],
    run: function run(n, writes, step) {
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
  io_uring: {
    series: "L07",
    name: "提交环消费",
    question: "环里放好 4 个 SQE，一次 io_uring_enter 就提交 4 个吗？",
    options: [
      "普通 ring，提交并等完成",
      "SQPOLL，enter 只唤醒线程"
    ],
    control: {"label":"SQ 环里写好的 SQE 个数","min":0,"max":4,"initial":4},
    predict: "这次 enter 返回时，内核消费了几个 SQE？",
    answers: [
      0,
      1,
      2,
      3,
      4
    ],
    hint: "io_submit_sqes 取的是 to_submit 与环里实际个数的较小值；SQPOLL 模式下 enter 自己一个都不消费。",
    boundary: "to_submit 固定为 4，环容量足够，不模拟 SQ 环满、array 下标越界（sq_dropped）、CQ overflow、io-wq punt、min_complete 超时与 IOPOLL。普通 ring 一律带 IORING_ENTER_GETEVENTS，min_complete 为 1。",
    code: [
      "entries = sq.tail - sq.head",
      "submit = min(to_submit, entries)",
      "if submit != to_submit: return submit",
      "SQPOLL: wake iou-sqp; submit = 0",
      "io_cqring_wait(min_complete)"
    ],
    run: function run(n, queued, step) {
      const take=Math.min(4,queued);
      const state={'SQ head':0,'SQ tail':queued,'已提交 SQE':0,'enter 返回值':'—','等完成':'否'};
      step(0,'读 SQ 环','用户写 tail，内核从 head 开始消费。',state);
      if (n===1) {
        state['enter 返回值']=4;
        step(3,'唤醒 iou-sqp 线程','SQPOLL 模式不调 io_submit_sqes，只 wake_up。',state);
        step(3,'enter 立即返回 to_submit','SQ 环原样留给内核线程，head 没有前进。',state);
        return 0;
      }
      state['SQ head']=take; state['已提交 SQE']=take;
      step(1,'io_submit_sqes 消费','entries 取 to_submit 与环里个数的较小值。',state);
      state['enter 返回值']=take; state['等完成']=take===4?'是':'否';
      step(2,'比较返回值与 to_submit',take===4?'两者相等，继续往下走。':'不相等，直接跳到返回，不等完成。',state);
      if (take===4) step(4,'io_cqring_wait 等完成','CQ 环里至少攒够 min_complete 个才返回。',state);
      return take;
    }
  },
  eventfd: {
    series: "L08",
    name: "eventfd 计数",
    question: "通知累积了多次，一次 read 能取走几个？",
    options: [
      "普通模式",
      "EFD_SEMAPHORE"
    ],
    control: {"label":"写入 1 的次数","min":0,"max":6,"initial":3},
    predict: "第一次 read 后还可读吗？",
    answers: [
      "仍可读",
      "不再可读",
      "首次即 EAGAIN"
    ],
    hint: "普通读取取走整个计数；信号量模式每次只取一。",
    boundary: "初值 0，非阻塞，按 8 字节读写且只有一个读者，观察水平触发的可读条件。",
    code: [
      "counter += writes",
      "if counter == 0: EAGAIN",
      "read = semaphore ? 1 : counter",
      "counter -= read"
    ],
    run: function run(n, writes, step) {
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
  irq: {
    series: "L08",
    name: "中断后半段交给谁",
    question: "同一个中断到来，重活儿交给谁才允许睡？",
    options: [
      "handler 就地做完",
      "raise_softirq 交给软中断",
      "返回 IRQ_WAKE_THREAD"
    ],
    control: {"label":"这段重活儿要睡眠的次数","min":0,"max":2,"initial":0},
    predict: "这份重活儿最后在哪儿跑完？",
    answers: [
      "就地做完",
      "退出中断时跑完",
      "交给 irq 线程，能睡",
      "非法：这里不能睡"
    ],
    hint: "硬中断与软中断都带着抢占计数，睡眠会触发 scheduling while atomic；只有 irq 线程是真正的进程上下文。",
    boundary: "单根中断线、一个 action，不模拟共享中断的伪中断记账（note_interrupt）、oneshot 屏蔽与强制线程化。软中断以 NET_RX 为例，只走「中断里置位、退出中断时执行」这条路，不模拟 ksoftirqd 兜底与 PREEMPT_RT。ksoftirqd 线程本身在两轮之间可以睡，但软中断处理函数内部不能睡。",
    code: [
      "irq_enter: preempt_count += HARDIRQ_OFFSET",
      "res = action->handler(irq, dev_id)",
      "res == IRQ_HANDLED: 计数并返回",
      "res == IRQ_WAKE_THREAD: __irq_wake_thread()",
      "raise_softirq_irqoff(nr): 置 pending 位",
      "if !in_interrupt(): wakeup_softirqd()",
      "irq exit: invoke_softirq()",
      "irq 线程: action->thread_fn()"
    ],
    run: function run(n, sleeps, step) {
      const state={'上下文':'硬中断','抢占计数':'HARDIRQ','剩余睡眠':sleeps,'结果':'handler 运行中'};
      step(0,'进入硬中断上下文','入口先把抢占计数加上 HARDIRQ_OFFSET。',state);
      step(1,'调用 action->handler','handler 运行时中断是关着的，开了会 WARN。',state);
      if (!n) {
        state['结果']=sleeps?'非法：这里不能睡':'就地做完';
        step(1,'在 handler 里做重活儿',sleeps?'抢占计数非零，睡眠会触发 scheduling while atomic。':'不睡眠就能在这里做完。',state);
        state['上下文']='被打断的代码';
        step(2,'返回 IRQ_HANDLED','没有后续动作，中断直接返回。',state);
      } else if (n===1) {
        state['结果']='已置 pending 位';
        step(4,'handler 里 raise_softirq_irqoff(NET_RX)','只往 per-CPU pending 位图置一位。',state);
        state['结果']='不唤醒 ksoftirqd';
        step(5,'检查 in_interrupt()','在中断里，什么都不做，等退出时统一处理。',state);
        state['上下文']='软中断'; state['抢占计数']='SOFTIRQ';
        state['结果']=sleeps?'非法：这里不能睡':'退出中断时跑完';
        step(6,'退出中断时跑 NET_RX','抢占计数换成 SOFTIRQ_OFFSET，仍然不能睡。',state);
      } else {
        state['结果']='已唤醒 irq 线程';
        step(3,'返回 IRQ_WAKE_THREAD','__irq_wake_thread 置 IRQTF_RUNTHREAD 并唤醒线程。',state);
        state['上下文']='irq 线程'; state['抢占计数']='0';
        step(7,'线程被调度上来','irq/N-name 是普通内核线程，跑在进程上下文。',state);
        state['剩余睡眠']=0; state['结果']='交给 irq 线程，能睡';
        step(7,'执行 action->thread_fn','需要等慢总线时可以直接睡眠。',state);
      }
      return state['结果'];
    }
  },
  signal: {
    series: "L08",
    name: "一位一次还是真排队",
    question: "同一个信号连发几次，进程能收到几次？",
    options: [
      "普通信号 SIGTERM",
      "实时信号（sigqueue 发）",
      "普通信号被 blocked 屏蔽"
    ],
    control: {"label":"同一个信号连发次数","min":1,"max":3,"initial":3},
    predict: "这一轮下来，进程收到几次？",
    answers: [
      0,
      1,
      2,
      3
    ],
    hint: "位图管「有没有」，链表管「排了几个」；普通信号被 legacy_queue 挡成一位一次，实时信号每次都排一个节点。",
    boundary: "单线程进程、信号都没被忽略、动作表里有用户处理函数。实时信号只模拟 sigqueue 发的 SI_QUEUE，不模拟 kill 发实时信号分配失败时丢 siginfo；不模拟 RLIMIT_SIGPENDING 溢出、synchronous 信号优先与 ptrace。屏蔽分支只看屏蔽期间，不模拟解除屏蔽后的补投递。",
    code: [
      "pending = shared_pending 或 t->pending",
      "if legacy_queue(pending, sig): goto ret",
      "q = sigqueue_alloc(); list_add_tail(); sigaddset()",
      "recalc_sigpending_tsk: PENDING(pending, blocked)",
      "sig = next_signal(pending, &current->blocked)",
      "collect_signal: 摘节点，最后一个才 sigdelset"
    ],
    run: function run(n, sends, step) {
      const state={'已发':0,'位图位':'未置','队列节点':0,'已投递':0,'屏蔽':n===2?'是':'否'};
      step(0,'挑队列','kill 用 PIDTYPE_TGID，信号落在线程组共享队列。',state);
      for (let i=1;i<=sends;i++) {
        state['已发']=i;
        if (n===1) {
          state['队列节点']++; state['位图位']='已置';
          step(2,`第 ${i} 次发送`,'实时信号不走 legacy_queue，每次都分配节点并置位。',state);
        } else if (i===1) {
          state['队列节点']=1; state['位图位']='已置';
          step(2,'第 1 次发送','位图里还没有这一位，分配节点并置位。',state);
        } else {
          step(1,`第 ${i} 次发送`,'legacy_queue 命中：普通信号且位图已置，直接丢掉。',state);
        }
      }
      if (n===2) {
        step(3,'回到用户态前那道门','待处理位图去掉屏蔽位后为空，TIF_SIGPENDING 不置位。',state);
        step(4,'next_signal 取号','x = *s &~ *m 为 0，被屏蔽的信号在这一层就被跳过。',state);
        return 0;
      }
      while (state['队列节点']>0) {
        state['队列节点']--; state['已投递']++;
        const last=state['队列节点']===0;
        if (last) state['位图位']='未置';
        step(last?5:4,`第 ${state['已投递']} 轮取信号`,last?'链表里没有同号节点了，sigdelset 清掉位图这一位。':'还有同号节点在排队，跳过 sigdelset，位图位留着。',state);
      }
      step(4,'队列已空','get_signal 取不到信号，直接返回用户态。',state);
      return state['已投递'];
    }
  },
  pids: {
    series: "L09",
    name: "分层任务配额",
    question: "子组 pids.current 还没到上限，fork 为什么失败？",
    options: [
      "兄弟组有 1 个任务",
      "兄弟组有 3 个任务"
    ],
    control: {"label":"子组已有任务数","min":1,"max":5,"initial":4},
    predict: "本次创建会发生什么？",
    answers: [
      "成功",
      "子组超限",
      "父组超限"
    ],
    hint: "一次创建会同时计入子组与祖先；任一超限都要撤回本次记账。",
    boundary: "cgroup v2，子组上限 5、父组上限 7，父组只有这两个子组。已有任务可能在调低上限后超过配额，不模拟其他资源限制。",
    code: [
      "charge child",
      "if child ≤ 5: charge parent",
      "if a limit exceeded: roll back",
      "else: keep charges"
    ],
    run: function run(n, current, step) {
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
  ns: {
    series: "L09",
    name: "多层进程号",
    question: "同一个进程，从不同的 pid namespace 查它的号，得到什么？",
    options: [
      "从宿主机 pid ns 查",
      "从容器 pid ns 查",
      "从更内层 pid ns 查"
    ],
    control: {"label":"进程所在的 pid ns 层级","min":0,"max":2,"initial":1},
    predict: "这次查到的号是？",
    answers: [
      "4242",
      "1",
      "7",
      "查不到"
    ],
    hint: "pid_nr_ns 用查询方的 level 去索引 numbers[]；层级比进程深就没有对应槽位。",
    boundary: "一个进程对应一个 struct pid，numbers[] 每层一个槽位：宿主 4242、容器 1、更内层 7。只演示 pid_nr_ns 的取值，不模拟 alloc_pid 的分配、/proc/<pid>/status 的 NSpid 打印、pidfd 与 find_task_by_pid_ns；查询方只取祖先链上的 namespace。",
    code: [
      "ns = 查询方所在的 pid namespace",
      "if (ns->level > pid->level) return 0",
      "upid = &pid->numbers[ns->level]",
      "return upid->ns == ns ? upid->nr : 0"
    ],
    run: function run(n, level, step) {
      const nums=['4242','1','7'];
      const state={'查询方 level':n,'进程 level':level,'numbers[]':nums.slice(0,level+1).join(' / '),'槽位':'待定','返回值':'—'};
      step(0,'确定查询方',['查询方在第 0 层 pid namespace。','查询方在第 1 层 pid namespace。','查询方在第 2 层 pid namespace。'][n],state);
      if (n>level) {
        state['槽位']='无对应槽位';
        step(1,'比较层级','ns->level 大于 pid->level，numbers[] 里没有这一层。',state);
        state['返回值']='0';
        step(3,'返回 0','更内层的 pid namespace 里没有这个进程的槽位。',state);
        return '查不到';
      }
      state['槽位']='numbers['+n+']';
      step(1,'比较层级','ns->level 不超过 pid->level，可以索引。',state);
      state['槽位']='numbers['+n+'] = '+nums[n];
      step(2,'取出 upid','pid->numbers['+n+'] 记录着这一层的号。',state);
      state['返回值']=nums[n];
      step(3,'核对 upid->ns','upid->ns 与查询方是同一个 namespace，取出 nr。',state);
      return state['返回值'];
    }
  },
  watermark: {
    series: "L10",
    name: "回收水位",
    question: "空闲页已经高过 low，kswapd 还需要继续回收吗？",
    options: [
      "后台原先休眠",
      "后台正在回收"
    ],
    control: {"label":"可用于水位判断的空闲页","min":4,"max":14,"initial":10},
    predict: "按这次水位检查，后台该工作还是休眠？",
    answers: [
      "工作",
      "休眠"
    ],
    hint: "分配路径看 low，正在回收的后台看 high，两个检查点不同。",
    boundary: "单 zone、order 0、无保留页与水位提升，low=8、high=12。只演示水位检查对后台的信号，不含直接回收、唤醒竞态及睡眠前重试。",
    code: [
      "mark = running ? high : low",
      "balanced = free > mark",
      "wake or continue if not balanced"
    ],
    run: function run(n, free, step) {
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
  oom: {
    series: "L10",
    name: "谁最该被杀",
    question: "内存不够时，内核怎么算出谁最该被杀？",
    options: [
      "批处理是普通进程",
      "批处理设了 oom_score_adj=-1000",
      "批处理是内核线程"
    ],
    control: {"label":"缓存的 oom_score_adj","min":-1000,"max":1000,"initial":0,"step":50},
    predict: "最后被杀的是哪个任务？",
    answers: [
      "批处理",
      "缓存",
      "监控"
    ],
    hint: "分数 = 占用页数 + adj × totalpages/1000；adj 为 -1000 直接记 LONG_MIN，比较时只有严格小于才被跳过。",
    boundary: "全局 OOM，totalpages 取 1000 页，于是 oom_score_adj 每 1 分恰好折合 1 页；扫描顺序固定为批处理 → 缓存 → 监控，rss、swap 与页表合并成占用页数。不模拟 memcg 与 cpuset 约束、oom_task_origin、MMF_OOM_SKIP、oom_reaper 与整组杀。",
    code: [
      "chosen_points = LONG_MIN",
      "if is_global_init(p) or PF_KTHREAD: next",
      "if adj == OOM_SCORE_ADJ_MIN: points = LONG_MIN",
      "points = rss + swapents + pgtables + adj * totalpages / 1000",
      "if points == LONG_MIN or points < chosen_points: next",
      "chosen, chosen_points = p, points",
      "oom_kill_process(chosen)"
    ],
    run: function run(n, adj, step) {
      const tasks=[['批处理',300,n===1?-1000:0],['缓存',250,adj],['监控',200,0]];
      const state={'扫描到':'—','本轮分数':'—','已选':'无','已选分数':'LONG_MIN'};
      let best=-Infinity;
      step(0,'开始扫描','全局 OOM 走 for_each_process，chosen_points 从 LONG_MIN 起。',state);
      for (const [name,pages,own] of tasks) {
        state['扫描到']=name;
        if (name==='批处理' && n===2) {
          state['本轮分数']='—';
          step(1,'跳过'+name,'内核线程在扫描入口就被 oom_unkillable_task 拦下，不进算分。',state);
          continue;
        }
        if (own===-1000) {
          state['本轮分数']='LONG_MIN';
          step(2,'给'+name+'记免死','占用 '+pages+' 页，但 oom_score_adj 为 -1000，oom_badness 直接返回 LONG_MIN。',state);
          step(4,'跳过'+name,'LONG_MIN 不参与比较，已选不变。',state);
          continue;
        }
        const points=pages+own;
        state['本轮分数']=points;
        step(3,'给'+name+'算分',own?'占用 '+pages+' 页 + adj '+own+' × 1000/1000 = '+points+'。':'占用 '+pages+' 页，adj 为 0，分数 '+points+'。',state);
        if (points<best) step(4,'跳过'+name,points+' 小于已选分数 '+best+'。',state);
        else {
          const reason=best===-Infinity?points+' 分成为第一个候选。'
            :points===best?'同为 '+points+' 分，只有严格小于才跳过，后扫到的胜出。'
            :points+' 高于已选分数 '+best+'，改成选它。';
          best=points; state['已选']=name; state['已选分数']=points;
          step(5,'改选'+name,reason,state);
        }
      }
      state['扫描到']='—'; state['本轮分数']='—';
      step(6,'杀掉'+state['已选'],'先发 SIGKILL，再 mark_oom_victim 让它能用保留内存退出。',state);
      return state['已选'];
    }
  },
  lsm: {
    series: "L11",
    name: "权限检查的先后",
    question: "root 打开一个 0600 的文件写，为什么还会被拒？",
    options: [
      "普通用户（无 CAP_DAC_OVERRIDE）",
      "root（有 CAP_DAC_OVERRIDE）"
    ],
    control: {"label":"LSM 对这次写入的判定（0 放行，1 拒绝）","min":0,"max":1,"initial":0,"step":1},
    predict: "这次 inode_permission 返回什么？",
    answers: [
      "0（放行）",
      "-EACCES（rwx 位先拒，LSM 未被询问）",
      "-EACCES（LSM 拒绝）"
    ],
    hint: "capability 不是独立一层：它在 rwx 位那一层里把 -EACCES 变成 0，绕不过排在最后的 LSM。",
    boundary: "只看一次 inode_permission(MAY_WRITE) 的五步：只读挂载、immutable、rwx 位与 ACL、capability 绕过、设备 cgroup、LSM。文件是 0600、属主不是当前任务，inode 的 uid/gid 在当前 user namespace 里都有映射。不模拟 may_lookup 的 IOP_FASTPERM_MAY_EXEC 快路径、idmapped mount、may_open 传的 MAY_OPEN（本树里没有内建 LSM 在 inode_permission 钩子里读它），以及 audit 记录。",
    code: [
      "if sb_rdonly(sb) or IS_IMMUTABLE(inode): return -EROFS / -EPERM",
      "ret = acl_permission_check(inode, mask)   # rwx 位与 ACL",
      "if ret == -EACCES: ret = capable_wrt_inode_uidgid(CAP_DAC_OVERRIDE) ? 0 : -EACCES",
      "if ret: return ret",
      "ret = devcgroup_inode_permission(inode, mask)",
      "return security_inode_permission(idmap, inode, mask)"
    ],
    run: function run(n, deny, step) {
      const state={'当前层':'挂载与 immutable','rwx 位':'待判','capability':'未问','LSM':'未被询问','返回':'继续'};
      step(0,'检查挂载与 immutable','只读挂载或 immutable 在这一步就拒，与身份无关。',state);
      state['当前层']='rwx 位与 ACL'; state['rwx 位']='不通过'; state['返回']='-EACCES';
      step(1,'比对 rwx 位与 ACL','文件是 0600，属主不是当前任务。',state);
      state['当前层']='capability';
      if (!n) {
        state['capability']='无 CAP_DAC_OVERRIDE';
        step(2,'问 CAP_DAC_OVERRIDE','没有这个能力，rwx 位的结论保持不变。',state);
        state['当前层']='提前返回';
        step(3,'提前返回 -EACCES','前面几层拒了，设备 cgroup 与 LSM 都不会被问到。',state);
        return '-EACCES（rwx 位先拒，LSM 未被询问）';
      }
      state['capability']='CAP_DAC_OVERRIDE 生效'; state['rwx 位']='被绕过'; state['返回']='0';
      step(2,'问 CAP_DAC_OVERRIDE','普通文件的 MAY_WRITE 不走 CAP_DAC_READ_SEARCH，只问 CAP_DAC_OVERRIDE。',state);
      state['当前层']='设备 cgroup';
      step(4,'问设备 cgroup','非块设备、非字符设备，直接返回 0。',state);
      state['当前层']='LSM'; state['LSM']=deny?'拒绝':'放行'; state['返回']=deny?'-EACCES':'0';
      step(5,'问 LSM',deny?'策略没有放行这次写入。':'所有 LSM 都返回默认值 0。',state);
      return deny?'-EACCES（LSM 拒绝）':'0（放行）';
    }
  },
  selinux: {
    series: "L11",
    name: "两层缓存与一次判定",
    question: "同一个 shadow_t 文件，第二次判定还查策略吗？",
    options: [
      "主体域 unconfined_t",
      "主体域 httpd_t"
    ],
    control: {"label":"此前已判定过的次数（0 首次，1 再次）","min":0,"max":1,"initial":0,"step":1},
    predict: "对 /etc/shadow 的这次写入判定返回什么？",
    answers: [
      "0（放行，不记日志）",
      "-EACCES（记 avc: denied）"
    ],
    hint: "每任务缓存只收目录，文件永远落到 AVC。缓存只省掉重活，不改判定。",
    boundary: "只判两个对象：目录 /etc（etc_t，dir）与文件 /etc/shadow（shadow_t，file）。假设策略里有 allow unconfined_t shadow_t:file write、没有 allow httpd_t shadow_t:file write——策略文件不在内核树里，这是设想的。假设全局 enforcing=1、两个域都不是 permissive、没有 dontaudit / auditallow 规则、策略未重新加载、每任务缓存四个槽都归这两个对象。不模拟 neveraudit、permissive 域的 avc_update_node 补权限、扩展权限 xperms，以及每任务缓存命中时那段内联的 enforcing 判断。",
    code: [
      "perms = file_mask_to_av(inode->i_mode, mask)",
      "rc = task_avdcache_search(tsec, isec)   # 非目录直接 -ENOENT",
      "if rc == 0: denied = perms & ~avdc->avd.allowed   # 每任务缓存命中",
      "else: rc = avc_has_perm_noaudit(sid, isec->sid, isec->sclass, perms); task_avdcache_update()",
      "  node = avc_lookup(ssid, tsid, tclass)   # 命中则直接算 denied",
      "  if !node: avc_perm_nonode → security_compute_av → avc_insert",
      "  if denied: avc_denied() → enforcing && !permissive ? -EACCES : 0",
      "audited = avc_audit_required(perms, avd, rc); if audited: audit_inode_permission()"
    ],
    run: function run(n, seen, step) {
      const denied=n===1;
      const state={'对象':'/etc（dir）','每任务 AVD 缓存':'待查','AVC':'待查','判定':'待定','审计':'不记'};
      step(0,'目录的 MAY_EXEC 译成 DIR__SEARCH','目录的 x 位对应 search，不是 execute。',state);
      if (seen) {
        state['每任务 AVD 缓存']='命中'; state['AVC']='未查'; state['判定']='0';
        step(2,'每任务缓存命中','目录条目还在，连 AVC 都不用查。',state);
      } else {
        state['每任务 AVD 缓存']='未命中';
        step(1,'查每任务缓存，未命中','四个槽都是空的。',state);
        state['每任务 AVD 缓存']='已写入'; state['AVC']='已写入'; state['判定']='0';
        step(5,'AVC 未命中，跑 security_compute_av 并写回','结果同时填进每任务缓存，update 只收目录条目。',state);
      }
      state['对象']='/etc/shadow（file）'; state['每任务 AVD 缓存']='待查'; state['AVC']='待查'; state['判定']='待定'; state['审计']='不记';
      step(0,'文件的 MAY_WRITE 译成 FILE__WRITE','文件走 file 类的 write 位。',state);
      state['每任务 AVD 缓存']='不适用（非目录）';
      step(1,'每任务缓存直接返回 -ENOENT','task_avdcache_search 开头按 sclass 挡掉非目录。',state);
      if (seen) {
        state['AVC']='命中'; state['判定']=denied?'-EACCES':'0';
        step(4,'AVC 哈希命中','denied = perms & ~node->avd.allowed，缓存里就是上次那份判定。',state);
      } else {
        state['AVC']='已写入'; state['判定']=denied?'-EACCES':'0';
        step(5,'AVC 未命中，跑 security_compute_av 并写回','双层 ebitmap × avtab 是这条路上唯一的重活。',state);
      }
      step(6,'avc_denied 判 enforcing',denied?'全局 enforcing 且域不是 permissive，返回 -EACCES。':'没有 denied 位，不进 avc_denied。',state);
      state['审计']=denied?'记 avc: denied':'不记';
      step(7,'avc_audit_required 决定要不要写日志',denied?'auditdeny 默认全 1，被拒的位要写日志。':'没有 auditallow 规则，直接返回 rc。',state);
      return denied?'-EACCES（记 avc: denied）':'0（放行，不记日志）';
    }
  },
  ept: {
    series: "L12",
    name: "两层地址转换",
    question: "客体页表已经找到物理页，CPU 能直接访问宿主内存吗？",
    options: [
      "EPT 完整",
      "EPT 缺少第 2 页",
      "客体未映射第二页"
    ],
    control: {"label":"客体虚拟地址（KiB）","min":0,"max":7,"initial":4},
    predict: "最后一步是什么？",
    answers: [
      "访问宿主页",
      "客体缺页",
      "EPT violation"
    ],
    hint: "第一层缺映射由客体处理，第二层缺映射才在这里触发 EPT violation。",
    boundary: "4 KiB 页，页号从 0 开始，GVA 页 0、1 分别映到 GPA 页 5、2。忽略页表遍历本身的二次转换、权限与 TLB。",
    code: [
      "vpn, offset = divmod(gva, 4)",
      "gpn = guest[vpn] or #PF",
      "hpn = EPT[gpn] or violation",
      "hpa = 4 * hpn + offset"
    ],
    run: function run(n, address, step) {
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
  virtio: {
    series: "L12",
    name: "要不要敲门铃",
    question: "guest 往 virtqueue 塞了描述符，宿主什么时候被叫醒？",
    options: [
      "未协商 EVENT_IDX，宿主照常要通知",
      "未协商 EVENT_IDX，宿主设了 NO_NOTIFY",
      "协商 EVENT_IDX，宿主写下 avail_event=98"
    ],
    control: {"label":"本次 kick 前新增的描述符数","min":1,"max":8,"initial":2},
    predict: "这次 kick 会不会写门铃？",
    answers: [
      "已写门铃",
      "未写门铃"
    ],
    hint: "没有 EVENT_IDX 时只看 used->flags 的 NO_NOTIFY 位；有 EVENT_IDX 时要 new 跨过 avail_event 才 kick。",
    boundary: "split vring、单个队列，影子索引固定在 100，宿主写在 used 环尾的 avail_event 固定为 98。只算 guest 侧 virtqueue_kick_prepare_split 的判断，不模拟 packed vring、宿主侧 vhost_notify、irqfd 注入与门铃之后的 EPT violation。",
    code: [
      "avail->ring[old..new-1] = head; virtio_wmb()",
      "avail->idx = avail_idx_shadow",
      "old = new - num_added; num_added = 0",
      "need = vring_need_event(avail_event, new, old)",
      "need = !(used->flags & VRING_USED_F_NO_NOTIFY)",
      "if need: iowrite16(vq->index, notify)",
      "else: 不写门铃，等宿主自己来看"
    ],
    run: function run(n, added, step) {
      const shadow=100, event=98, old=shadow-added, u16=v=>v&0xffff;
      const state={'本批新增':added,'影子索引':shadow,'已发布 avail->idx':old,
        '宿主约定':n===2?'avail_event=98':n===1?'used->flags=NO_NOTIFY':'used->flags=0','门铃':'待定'};
      step(0,'填好描述符与 ring[]','本批 '+added+' 个描述符已写进 avail->ring[]，virtio_wmb 之后才发布。',state);
      state['已发布 avail->idx']=shadow;
      step(1,'发布 avail->idx','宿主看到 idx 变成 '+shadow+' 时，ring[] 里的内容一定已经就绪。',state);
      step(2,'取出 old 与 new','old = '+shadow+' - '+added+' = '+old+'，new = '+shadow+'，num_added 清零。',state);
      let need;
      if (n===2) {
        need=u16(shadow-event-1)<u16(shadow-old);
        state['门铃']=need?'需要 kick':'不必 kick';
        step(3,'按事件索引判断','vring_need_event('+event+', '+shadow+', '+old+')：'+(need?'new 跨过了 avail_event。':'new 还没跨过 avail_event。'),state);
      } else {
        need=n===0;
        state['门铃']=need?'需要 kick':'不必 kick';
        step(4,'看宿主的抑制位',n===1?'used->flags 里 NO_NOTIFY 置位，这次不必通知宿主。':'used->flags 没有 NO_NOTIFY，宿主等着被叫醒。',state);
      }
      state['门铃']=need?'已写门铃':'未写门铃';
      step(need?5:6,need?'写门铃':'不写门铃',need?'vp_notify 往通知寄存器写队列号，宿主侧的等待者被唤醒。':'宿主下次自己来看 avail->idx，省下一次 MMIO 写。',state);
      return state['门铃'];
    }
  },
  tokens: {
    series: "L13",
    name: "令牌不足时",
    question: "令牌只够半个包，整形与限速丢弃有什么区别？",
    options: [
      "TBF 排队整形",
      "police 超限丢弃"
    ],
    control: {"label":"到包前空闲时间（ms）","min":0,"max":10,"initial":4},
    predict: "这个包到达时会怎样？",
    answers: [
      "立即通过",
      "排队等待",
      "丢弃"
    ],
    hint: "令牌不足时，整形器可以等待补充，配置为 drop 的监管动作直接丢弃。",
    boundary: "令牌初始耗尽，每 ms 补 100 B，上限 800 B。只来一个 600 B 包，队列有空间，不考虑峰值桶、头部开销和定时误差。",
    code: [
      "credit = min(800, idle * 100)",
      "if credit ≥ 600: consume",
      "else if police: drop",
      "else: wait for deficit and send"
    ],
    run: function run(n, idle, step) {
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
  },
  conntrack: {
    series: "L13",
    name: "认流与确认",
    question: "同一个五元组，conntrack 靠什么认出它是新流还是已有流？",
    options: [
      "首包，表里没有这个五元组",
      "同向后续包，对端已回过包",
      "对端回复方向的包"
    ],
    predict: "这个包被标成哪种 ctinfo？",
    answers: [
      "IP_CT_NEW",
      "IP_CT_ESTABLISHED",
      "IP_CT_ESTABLISHED_REPLY"
    ],
    hint: "回复方向不看 status，直接是 ESTABLISHED_REPLY；只有原始方向才去看 IPS_SEEN_REPLY。",
    boundary: "只走 IPv4 转发路径的 PRE_ROUTING 与 POST_ROUTING 两个 conntrack 钩子。不模拟 LOCAL_OUT / LOCAL_IN 的确认位置、zone 二次查找、TCP 状态机、helper、expect、表满丢包与端口复用撞表。条目已在表里但还没见过回复包时，原始方向的包仍是 IP_CT_NEW，这里只演示已见过回复的那一种。",
    code: [
      "tuple = nf_ct_get_tuple(skb)",
      "h = __nf_conntrack_find_get(net, tuple, hash)",
      "if !h: h = init_conntrack(net, tuple)",
      "ctinfo = dir == REPLY ? ESTABLISHED_REPLY : SEEN_REPLY ? ESTABLISHED : NEW",
      "nf_ct_set(skb, ct, ctinfo)",
      "if ctinfo == ESTABLISHED_REPLY: test_and_set_bit(IPS_SEEN_REPLY)",
      "POST_ROUTING: if !confirmed: __nf_conntrack_confirm(skb)"
    ],
    run: function run(n, value, step) {
      const state={'查表':'未查','方向':'—','ct->status':'—','skb ctinfo':'—','哈希表':n?'有条目':'无条目'};
      step(0,'从包头抽出五元组',n===2?'源和目的对调，正好是条目的 reply tuple。':n?'和首包是同一组地址与端口。':'conntrack 的查表钩子注册在 PRE_ROUTING，优先级 -200。',state);
      if (!n) {
        state['查表']='未命中';
        step(1,'按哈希查全局表','表里没有这个五元组，查找返回空。',state);
        state['方向']='ORIGINAL'; state['ct->status']='0';
        step(2,'新建未确认条目','新条目 status 从 0 开始，既没有 IPS_SEEN_REPLY 也没有 IPS_CONFIRMED。',state);
        state['skb ctinfo']='IP_CT_NEW';
        step(3,'按方向与 status 定 ctinfo','原始方向且没见过回复包，只能是 IP_CT_NEW。',state);
        step(4,'把条目挂到 skb 上','条目此刻只跟着这个 skb；查表会跳过未确认的条目，别的 CPU 还看不到它。',state);
        state['ct->status']='IPS_CONFIRMED'; state['哈希表']='有条目';
        step(6,'POST_ROUTING 确认条目','nf_conntrack_confirm 发现它未确认，才插进哈希表并置 IPS_CONFIRMED。',state);
        return 'IP_CT_NEW';
      }
      state['查表']='命中'; state['方向']=n===2?'REPLY':'ORIGINAL';
      state['ct->status']=n===2?'IPS_CONFIRMED':'IPS_SEEN_REPLY|IPS_CONFIRMED';
      step(1,'按哈希查全局表',n===2?'命中的是 IP_CT_DIR_REPLY 那一半。':'条目已确认，在哈希表里查得到。',state);
      state['skb ctinfo']=n===2?'IP_CT_ESTABLISHED_REPLY':'IP_CT_ESTABLISHED';
      step(3,'按方向与 status 定 ctinfo',n===2?'回复方向不看 status，直接是 IP_CT_ESTABLISHED_REPLY。':'原始方向且 IPS_SEEN_REPLY 已置位，是 IP_CT_ESTABLISHED。',state);
      step(4,'把条目挂到 skb 上','还是同一个条目，只是引用计数加一。',state);
      if (n===2) {
        state['ct->status']='IPS_SEEN_REPLY|IPS_CONFIRMED';
        step(5,'置上 IPS_SEEN_REPLY','test_and_set_bit 之前是 0 才发 IPCT_REPLY 事件，所以只发一次。',state);
      }
      step(6,'POST_ROUTING 不再确认',n===2?'条目已确认；即使走到 __nf_conntrack_confirm，非原始方向也在开头直接返回 NF_ACCEPT。':'条目早已确认，nf_conntrack_confirm 不会进 __nf_conntrack_confirm。',state);
      return state['skb ctinfo'];
    }
  }
};
if (typeof module !== 'undefined') module.exports = scenes;
else mountSystemsLab('linux-kernel', scenes);
