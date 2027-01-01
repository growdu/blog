'use strict';
// 后台写脏页 —— 轨迹逻辑
module.exports = function run(n, limit, step) {
      const state = {'扫描位置':'起点','上限':limit,'已写':0,'仍脏':4};
      step(0,'估算后开始扫描','本例的目标是尽量攒够四个可复用页。',state);
      if (!limit) {
        step(1,'本轮不写','配成零会停掉这条后台清理路径，不影响检查点写页。',state);
        return '停写';
      }
      for (const page of 'ABCD') {
        state['扫描位置']=page;
        if (n && 'BC'.includes(page)) {
          step(2,'跳过 '+page,page==='B'?'仍有引用。':'使用计数非零。',state);
          continue;
        }
        state['已写']++; state['仍脏']--;
        step(3,'写出 '+page,'未被固定且使用计数为零，可以清理。',state);
        if (state['已写']===limit) break;
      }
      step(4,'本轮结束',state['已写']===limit?'触及写页上限。':'扫完了指定范围。',state);
      return state['仍脏']?'写了一部分':'全部写完';
    };
