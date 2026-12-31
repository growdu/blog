'use strict';
// 权限检查的先后 —— 轨迹逻辑
module.exports = function run(n, deny, step) {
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
    };
