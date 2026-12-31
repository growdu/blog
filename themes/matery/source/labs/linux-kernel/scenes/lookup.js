'use strict';
// dentry 缓存命中 —— 轨迹逻辑
module.exports = function run(n, times, step) {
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
    };
