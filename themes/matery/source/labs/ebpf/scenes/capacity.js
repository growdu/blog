'use strict';
// map 容量与装载 —— 轨迹逻辑
module.exports = function run(n, keys, step) {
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
    };
