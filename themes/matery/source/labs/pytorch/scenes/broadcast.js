'use strict';
// 张量广播与步长 —— 轨迹逻辑
module.exports = function run(n, length, step) {
      const target=[2,3], shape=n?[length,1]:[1,length], stride=[shape[1],1];
      const state={'B 形状':shape.join(' × '),'B 步长':stride,'读取下标':'待算'};
      step(0,'查看原始存储','B 只有一个向量的空间。',state);
      for (const axis of [1,0]) {
        const expand=shape[axis]===1, ok=expand || shape[axis]===target[axis];
        step(1,`对齐维度 ${axis}`,ok?'尺寸相等或允许扩展。':'两个不同的非单例尺寸不能对齐。',state);
        if (!ok) return '无法广播';
        if (expand) {
          stride[axis]=0;
          step(2,'将扩展维步长清零','沿此维移动不改变读取地址。',state);
        }
      }
      state['读取下标']=stride[0]+2*stride[1];
      step(3,'定位输出 [1,2] 对应的输入','用输出坐标乘以广播后的步长，再求和。',state);
      return String(state['读取下标']);
    };
