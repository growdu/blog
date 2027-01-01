'use strict';
// CUDA 索引 —— 轨迹逻辑
module.exports = function run(n, size, step) {
      const width=n?8:4, blocks=Math.ceil(size/width), start=(blocks-1)*width;
      const state = {'块数':blocks,'末块下标':'待算','跳过线程':0,'越界线程':0,'有效写入':0};
      step(0,'向上取整',`共启动 ${blocks*width} 个线程，前 ${start} 个下标都有效。`,state);
      state['末块下标']=`${start} … ${start+width-1}`;
      step(1,'展开末块线程号',`blockIdx.x = ${blocks-1}，块内线程号从 0 开始。`,state);
      const extra=blocks*width-size;
      if (n!==2) state['跳过线程']=extra;
      step(2,'检查写入条件',n===2?'本分支没有边界保护。':`下标从 ${size} 起的线程返回。`,state);
      state['有效写入']=size-start;
      state['越界线程']=extra-state['跳过线程'];
      step(3,'核对末块写入','恰好整除时，即使忘了保护也不一定暴露问题。',state);
      return state['越界线程']?'越界':extra?'部分跳过':'全部有效';
    };
