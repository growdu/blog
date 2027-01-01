'use strict';
// B-tree 页分裂 —— 轨迹逻辑
module.exports = function run(n, value, step) {
      const target = [20,50,60][n], left=[10,20,30,40];
      const state = {'目标':target,'左页':left.join(' '),'右页':'无','左页 high key':'无','读者':'左页'};
      step(0,'读者记住旧下行链接','父页此刻还只指向原来的叶页。',state);
      left.push(50);
      const right=left.splice(3), high=right[0];
      Object.assign(state,{'左页':left.join(' '),'右页':right.join(' '),'左页 high key':high});
      step(1,'写者插入 50 并分裂','先建立右链和分隔键，然后才向父页插入下行链接。',state);
      const move=target>high;
      if (move) state['读者']='右页';
      step(2,'检查叶页上界',move?'目标大于分隔键，沿右链前进。':'目标在左页范围内。',state);
      const answer=(move?right:left).includes(target)?state['读者']:'未命中';
      step(3,answer==='未命中'?'没有目标键':`命中${answer}`,'父页随后补上新链接，本次读者不依赖它。',state);
      return answer;
    };
