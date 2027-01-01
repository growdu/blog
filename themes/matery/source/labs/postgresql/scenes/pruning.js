'use strict';
// 列块裁剪 —— 轨迹逻辑
module.exports = function run(n, x, step) {
      const blocks=n?[[1,3,8],[2,5,9]]:[[1,2,3],[5,8,9]];
      const state={'目标':x,'块范围':'—','读取内容':'—','已读块数':0,'命中行数':0};
      for (const [i,block] of blocks.entries()) {
        const lo=Math.min(...block), hi=Math.max(...block);
        state['块范围']=`${i}: [${lo}, ${hi}]`; state['读取内容']='—';
        step(0,'查看块元数据','不用先解压就能比较端点。',state);
        if (x<lo || x>hi) step(1,'排除整块','没有一行能满足条件。',state);
        else {
          state['已读块数']++; state['读取内容']=block.join(', ');
          state['命中行数']+=block.filter(v=>v===x).length;
          step(2,'逐行验证','落在闭区间内只是必要条件。',state);
        }
      }
      return state['已读块数'];
    };
