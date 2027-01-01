'use strict';
// 由 tools/build-lab-scenes.cjs 从 scenes/ 聚合生成，请勿手改。
const scenes = {
  accounting: {
    series: "L1",
    name: "系统调用字节计数",
    question: "请求写 8 KiB，统计时应该累加 8 KiB 吗？",
    options: [
      "入口参数已保存",
      "入口记录未保存"
    ],
    control: {"label":"write 返回值（KiB，−1 表示错误）","min":-1,"max":8,"initial":3},
    predict: "本次能计入哪种写入？",
    answers: [
      "完整写入",
      "部分写入",
      "没有新增",
      "无法配对"
    ],
    hint: "入口记录的是请求量，返回时才知道成功写了多少；缺少入口记录不能归因。",
    boundary: "只做匿名字节计数，单线程单次调用，不采集内容。正返回值按整 KiB 缩放，忽略协议分类、过滤与事件传输损耗。",
    code: [
      "save request size by thread",
      "look up matching entry on return",
      "if matched: add max(ret, 0)",
      "delete temporary entry"
    ],
    run: function run(n, result, step) {
      const state={'请求 KiB':8,'配对记录':n?'无':'存在','返回值':'—','新增 KiB':0};
      step(0,'记下请求长度','入口不能预知内核会接受多少数据。',state);
      state['返回值']=result<0?'错误':`${result} KiB`;
      step(1,'返回时查临时记录',n?'缺少对应记录，本次不计入。':'同一线程的调用可以配对。',state);
      if (n) return '无法配对';
      state['新增 KiB']=Math.max(result,0);
      step(2,'累计实际字节数',result>0?'使用正返回值，不用请求长度。':'错误或零返回都没有新增字节。',state);
      state['配对记录']='无';
      step(3,'清理临时状态','下一次调用重新记账。',state);
      return result===8?'完整写入':result>0?'部分写入':'没有新增';
    }
  },
  capacity: {
    series: "L2",
    name: "map 容量与装载",
    question: "把容量从 4 调到 8，已创建的 map 会跟着变大吗？",
    options: [
      "装载前重设",
      "装载后只改配置"
    ],
    control: {"label":"不同统计键的个数","min":1,"max":10,"initial":6},
    predict: "这些键能全部放入吗？",
    answers: [
      "全部容纳",
      "容量不足"
    ],
    hint: "max_entries 在创建 map 时确定。改配置不会原地改变已创建的 map。",
    boundary: "普通非 LRU 哈希 map，初始为空，只插入互异的计数键，不删除。数值为教学示例，不模拟内存申请失败、复用或重新装载。",
    code: [
      "configure max_entries before load",
      "create map using current value",
      "later config changes do not resize map",
      "insert distinct keys until full"
    ],
    run: function run(n, keys, step) {
      const state={'配置容量':n?4:8,'实际容量':'未创建','已有键':0,'未能插入':0};
      step(0,'准备装载配置',n?'仍使用原来的 4 项。':'创建前已把容量改成 8 项。',state);
      const capacity=state['配置容量']; state['实际容量']=capacity;
      step(1,'创建 map','内核按此时的 max_entries 建立对象。',state);
      if (n) {
        state['配置容量']=8;
        step(2,'修改用户态配置','内核里仍是同一个对象。',state);
      }
      state['已有键']=Math.min(keys,capacity); state['未能插入']=keys-state['已有键'];
      step(3,'逐一插入新键',`尝试 ${keys} 个不同的键，已有键不被替换。`,state);
      return keys>capacity?'容量不足':'全部容纳';
    }
  }
};
if (typeof module !== 'undefined') module.exports = scenes;
else mountSystemsLab('ebpf', scenes);
