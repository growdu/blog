'use strict';
// 合并访存 —— 轨迹逻辑
module.exports = function run(n, offset, step) {
      const stride=[1,2,8][n], sectors=new Set();
      const state={'起点 B':offset*4,'地址范围 B':'待算','扇区数':0,'覆盖字节':0};
      step(0,'定位首地址',`相邻 lane 的地址相差 ${stride*4} B。`,state);
      for (let start=0;start<32;start+=8) {
        const first=(offset+start*stride)*4;
        state['地址范围 B']=`${first} … ${first+7*stride*4+3}`;
        step(1,`查看 lane ${start}–${start+7}`,'每八个 lane 展示一次，中间可能有未读的空隙。',state);
        for (let j=0;j<8;j++) sectors.add(Math.floor((first+j*stride*4)/32));
        state['扇区数']=sectors.size;
        step(2,'合并相同编号','整个 warp 共用这份扇区集合。',state);
      }
      state['覆盖字节']=32*sectors.size;
      step(3,'核对有效载荷',`实际请求 128 B，占扇区覆盖量的 ${(400/sectors.size).toFixed(1)}%。`,state);
      return String(sectors.size);
    };
