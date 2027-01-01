'use strict';
// 由 tools/build-lab-scenes.cjs 从 scenes/ 聚合生成，请勿手改。
const scenes = {
  timer: {
    series: "L2",
    name: "事件循环与定时器",
    question: "距离最近的定时器还有 5 ms，超时回调会按时开始吗？",
    options: [
      "就绪回调耗时 1 ms",
      "就绪回调耗时 4 ms"
    ],
    control: {"label":"连接到达时刻（ms）","min":0,"max":8,"initial":3},
    predict: "定时器回调会晚于 5 ms 吗？",
    answers: [
      "按时",
      "延迟"
    ],
    hint: "等待时限不限制文件事件回调能运行多久。",
    boundary: "单 worker 直接运行就绪回调，按实时时钟判断到期，忽略 nginx 缓存时间更新、延后事件与调度开销。时间相同时假设也取到就绪事件。",
    code: [
      "timeout = earliest timer",
      "now = min(arrival, timeout)",
      "if ready: run handler",
      "expire timers or poll again"
    ],
    run: function run(n, arrival, step) {
      const state={'时刻 ms':0,'到期 ms':5,'连接':'未处理','超期 ms':0};
      step(0,'查看最早的定时器','决定这次最多等 5 ms。',state);
      state['时刻 ms']=Math.min(arrival,5);
      step(1,'epoll_wait 返回',arrival<=5?'取到了就绪连接。':'没有就绪事件，等待到期。',state);
      if (arrival<=5) {
        state['时刻 ms']+=n?4:1; state['连接']='已处理';
        step(2,'运行就绪回调','到期的定时器不会抢占回调。',state);
      }
      const early=state['时刻 ms']<5;
      state['时刻 ms']=Math.max(5,state['时刻 ms']); state['超期 ms']=state['时刻 ms']-5;
      step(3,'运行定时回调',early?'还有时间，下一轮等到定时器到期。':'完成当前事件处理后检查到期时间。',state);
      return state['超期 ms']?'延迟':'按时';
    }
  },
  chain: {
    series: "L3",
    name: "短写与输出链",
    question: "一次写出只接受一部分数据，下次从哪个 buffer 继续？",
    options: [
      "A 4 B，B 6 B",
      "A 7 B，B 3 B"
    ],
    control: {"label":"本轮成功写出的字节数","min":0,"max":10,"initial":5},
    predict: "下一次还要处理哪个缓冲区？",
    answers: [
      "A",
      "B",
      "链已空"
    ],
    hint: "只推进实际写出的字节数；pos 到达 last 后跳过当前缓冲区。",
    boundary: "两个普通内存 buffer，初始 pos 为零，0 表示本轮不可写。忽略特殊标记和文件缓冲。",
    code: [
      "pending = bytes written",
      "advance = min(pending, last - pos)",
      "pos += advance; pending -= advance",
      "return first unfinished buffer"
    ],
    run: function run(n, written, step) {
      const lengths=n?[7,3]:[4,6];
      const state={'A pos/last':`0/${lengths[0]}`,'B pos/last':`0/${lengths[1]}`,'待核销 B':written,'链首':'A'};
      step(0,'取得写出结果','链中共有十字节待发。',state);
      for (const [i,len] of lengths.entries()) {
        const key='AB'[i], sent=Math.min(state['待核销 B'],len);
        state[key+' pos/last']=`${sent}/${len}`; state['待核销 B']-=sent;
        step(2,'推进 '+key,`该段实际写出 ${sent} 字节。`,state);
        if (sent<len) break;
        state['链首']=i?'链已空':'B';
      }
      step(3,'保存续写位置','已经送出的数据不会重新排队。',state);
      return state['链首'];
    }
  },
  location: {
    series: "L4",
    name: "location 查找",
    question: "请求 /img/7.png，最长前缀与正则谁会胜出？",
    options: [
      "普通前缀 /img/",
      "^~ /img/"
    ],
    control: {"label":"文件名中的数字","min":0,"max":9,"initial":7},
    predict: "最终使用哪条规则？",
    answers: [
      "精确匹配",
      "前缀匹配",
      "正则匹配"
    ],
    hint: "先看精确命中；最长前缀带 ^~ 时跳过同层正则。",
    boundary: "只有一层：= /img/0.png、/img/ 前缀以及正则 /[5-9]\\.png$。无内部跳转、查询参数或嵌套 location。",
    code: [
      "if uri == /img/0.png: return exact",
      "remember longest prefix",
      "unless ^~: try regex",
      "return winner"
    ],
    run: function run(n, digit, step) {
      const uri=`/img/${digit}.png`, exact=uri==='/img/0.png';
      const state={'URI':uri,'候选':exact?'精确匹配':'无','正则':'未检查'};
      step(0,'检查精确规则',exact?'精确命中，查找结束。':'继续寻找前缀。',state);
      if (!exact) {
        state['候选']='前缀匹配';
        step(1,'保留 /img/',n?'^~ 阻止本层正则检查。':'普通前缀还可能被正则替代。',state);
        if (!n) {
          const hit=/\/[5-9]\.png$/.test(uri);
          state['正则']=hit?'命中':'不匹配';
          if (hit) state['候选']='正则匹配';
          step(2,'测试文件名','只有数字 5 到 9 会匹配。',state);
        }
      }
      step(3,'应用选中配置',`本次采用${state['候选']}。`,state);
      return state['候选'];
    }
  },
  parser: {
    series: "L5",
    name: "分段请求行",
    question: "读到了 HTTP/1.1 后面的回车，请求行解析结束了吗？",
    options: [
      "CR 后跟 LF",
      "CR 后跟 X"
    ],
    control: {"label":"累计收到的字节数","min":12,"max":16,"initial":16},
    predict: "当前请求行的解析结果是什么？",
    answers: [
      "等待更多数据",
      "请求行完成",
      "请求行非法"
    ],
    hint: "读完 CR 后还需检查下一字节；输入不足不同于语法错误。",
    boundary: "固定 GET / HTTP/1.1 前缀，只跟踪版本尾部到行结束，不判断后续请求头、消息体和连接复用。",
    code: [
      "resume after HTTP/",
      "read version bytes",
      "if CR: expect LF",
      "if next != LF: invalid",
      "return OK or AGAIN"
    ],
    run: function run(n, count, step) {
      const line='GET / HTTP/1.1\r'+(n?'X':'\n');
      const state={'已读字节':11,'状态':'版本号','结果':'等待更多数据'};
      step(0,'已解析 GET / HTTP/','前 11 字节固定不变。',state);
      for (let i=11;i<count;i++) {
        state['已读字节']++;
        if (i===14) state['状态']='等待 LF';
        if (i===15) {
          state['状态']=line[i]==='\n'?'完成':'错误';
          state['结果']=line[i]==='\n'?'请求行完成':'请求行非法';
        }
        step(i<14?1:i===14?2:n?3:4,'读取 '+JSON.stringify(line[i]),i<14?'继续解析协议版本。':i===14?'回车本身还不是完整的 CRLF。':'检查是否为换行符。',state);
      }
      if (count<16) step(4,'保留当前状态','本批输入用尽，等待下一次可读。',state);
      return state['结果'];
    }
  },
  roundrobin: {
    series: "L6",
    name: "平滑加权轮询",
    question: "权重为 3:1，前四个请求会连续三次落到 A 吗？",
    options: [
      "A:B = 3:1",
      "A:B = 1:1",
      "B 已摘除"
    ],
    control: {"label":"请求序号","min":1,"max":8,"initial":3},
    predict: "最后一个请求交给谁？",
    answers: [
      "A",
      "B"
    ],
    hint: "给候选累加有效权重，再从胜者扣掉本轮总权重。平局保留排在前面的 A。",
    boundary: "同一个 worker，初始累计权重为零。只选首个上游，忽略失败重试、权重恢复与连接数上限。",
    code: [
      "current = [0, 0]",
      "add effective weights of eligible peers",
      "pick largest; subtract total weight"
    ],
    run: function run(n, count, step) {
      const a=n===1?1:3,b=n===2?0:1;
      const state={'A 累计':0,'B 累计':0,'已分配':'—'};
      let order='';
      step(0,'初始化累计权重',b?'两台都在候选集合。':'B 不参与本轮计算。',state);
      for (let i=1;i<=count;i++) {
        state['A 累计']+=a; state['B 累计']+=b;
        step(1,`第 ${i} 个请求`,`本轮有效权重总和为 ${a+b}。`,state);
        const key=b && state['B 累计']>state['A 累计']?'B':'A';
        state[key+' 累计']-=a+b; state['已分配']=order+=key;
        step(2,'选中 '+key,'扣减后的累计值将留给下一次选择。',state);
      }
      return order.at(-1);
    }
  },
  cache: {
    series: "L7",
    name: "响应缓存过期",
    question: "缓存文件还在磁盘上，是否一定可以直接返回？",
    options: [
      "过期后回源",
      "更新中允许使用旧副本"
    ],
    control: {"label":"当前秒数 now","min":7,"max":14,"initial":11},
    predict: "请求如何处理？",
    answers: [
      "返回新鲜副本",
      "回源更新",
      "返回旧副本"
    ],
    hint: "先比较 valid_sec 与当前秒数；过期后再看是否正在更新以及能否使用旧副本。",
    boundary: "同一缓存键，valid_sec=10，缓存文件可读。第二分支有其他请求正在更新并配置 use_stale updating；忽略重验证、锁等待和后台更新。",
    code: [
      "open cached file",
      "expired = valid_sec < now",
      "if expired: use stale while updating or fetch",
      "else: HIT"
    ],
    run: function run(n, now, step) {
      const state={'valid_sec':10,'now':now,'过期':'待检查','处理':'待定'};
      step(0,'命中磁盘文件','文件存在不代表内容仍在有效期内。',state);
      const expired=state.valid_sec<now;
      state['过期']=expired?'是':'否';
      step(1,'核对秒级时间戳','恰好相等时这个过期条件还不成立。',state);
      state['处理']=!expired?'返回新鲜副本':n?'返回旧副本':'回源更新';
      step(expired?2:3,'选择响应来源',!expired?'直接使用缓存。':n?'已有请求负责更新，当前请求可用旧数据。':'向上游请求新内容。',state);
      return state['处理'];
    }
  }
};
if (typeof module !== 'undefined') module.exports = scenes;
else mountSystemsLab('nginx', scenes);
