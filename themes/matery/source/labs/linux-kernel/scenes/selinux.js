'use strict';
// 两层缓存与一次判定 —— 轨迹逻辑
module.exports = function run(n, seen, step) {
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
    };
