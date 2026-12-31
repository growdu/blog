'use strict';
// 谁最该被杀 —— 轨迹逻辑
module.exports = function run(n, adj, step) {
      const tasks=[['批处理',300,n===1?-1000:0],['缓存',250,adj],['监控',200,0]];
      const state={'扫描到':'—','本轮分数':'—','已选':'无','已选分数':'LONG_MIN'};
      let best=-Infinity;
      step(0,'开始扫描','全局 OOM 走 for_each_process，chosen_points 从 LONG_MIN 起。',state);
      for (const [name,pages,own] of tasks) {
        state['扫描到']=name;
        if (name==='批处理' && n===2) {
          state['本轮分数']='—';
          step(1,'跳过'+name,'内核线程在扫描入口就被 oom_unkillable_task 拦下，不进算分。',state);
          continue;
        }
        if (own===-1000) {
          state['本轮分数']='LONG_MIN';
          step(2,'给'+name+'记免死','占用 '+pages+' 页，但 oom_score_adj 为 -1000，oom_badness 直接返回 LONG_MIN。',state);
          step(4,'跳过'+name,'LONG_MIN 不参与比较，已选不变。',state);
          continue;
        }
        const points=pages+own;
        state['本轮分数']=points;
        step(3,'给'+name+'算分',own?'占用 '+pages+' 页 + adj '+own+' × 1000/1000 = '+points+'。':'占用 '+pages+' 页，adj 为 0，分数 '+points+'。',state);
        if (points<best) step(4,'跳过'+name,points+' 小于已选分数 '+best+'。',state);
        else {
          const reason=best===-Infinity?points+' 分成为第一个候选。'
            :points===best?'同为 '+points+' 分，只有严格小于才跳过，后扫到的胜出。'
            :points+' 高于已选分数 '+best+'，改成选它。';
          best=points; state['已选']=name; state['已选分数']=points;
          step(5,'改选'+name,reason,state);
        }
      }
      state['扫描到']='—'; state['本轮分数']='—';
      step(6,'杀掉'+state['已选'],'先发 SIGKILL，再 mark_oom_victim 让它能用保留内存退出。',state);
      return state['已选'];
    };
