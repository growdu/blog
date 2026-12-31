'use strict';
// 设备号到 fops —— 轨迹逻辑
module.exports = function run(n, minor, step) {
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
    };
