'use strict';
// SDS 追加 —— 轨迹逻辑
module.exports = function run(n, add, step) {
      const mb = 1024*1024, len = n ? mb-8 : 12, need = len+add;
      let cap = len+4;
      const show = (line,title,why,size=len) => step(line,title,why,{'长度 B':size,'容量 B':cap,'剩余 B':cap-size,'需求 B':need});
      show(0,'计算新长度','已有空间可容纳四个新字节。');
      const grow = need>cap;
      show(1,'比较需求与容量',grow?'原容量不足。':'不需要申请额外空间。');
      const answer = !grow?'原地追加':need<mb?'需求翻倍':'需求加 1 MiB';
      if (grow) {
        cap = need<mb ? 2*need : need+mb;
        show(2,'预留容量',answer+'，此时尚未写入新字节。');
      }
      show(3,'追加完成','长度只增加实际写入的字节数。',need);
      return answer;
    };
