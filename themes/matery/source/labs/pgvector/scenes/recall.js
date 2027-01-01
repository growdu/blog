'use strict';
// 过滤与召回率 —— 轨迹逻辑
module.exports = function run(n, size, step) {
      const tenant=id=>'BDEG'.includes(id), truth=[...'ABCDEFG'].filter(tenant).slice(0,3);
      const stream=n===2?'ABCDEFG':'ABCEFG', result=[];
      let read=0;
      const state={'精确前三':truth,'已读候选':0,'通过过滤':'无','Recall@3':'待算'};
      step(0,'建立精确基线','精确扫描也限制同一租户，然后才取前三。',state);
      function consume() {
        const id=stream[read++];
        if (tenant(id)) result.push(id);
        state['已读候选']=read;
        state['通过过滤']=result.join(',') || '无';
      }
      while (read<size) consume();
      step(1,'过滤首批候选','索引返回的行还要通过租户条件。',state);
      while (n && result.length<3 && read<stream.length) {
        consume();
        step(2,'追加候选','补扫只能从近似候选流中继续取行。',state);
      }
      const hits=result.filter(id=>truth.includes(id)).length;
      state['Recall@3']=`${hits}/${truth.length}`;
      step(3,'计算 ID 交集','G 即使通过过滤，也不在真实前三名中。',state);
      return String(hits);
    };
