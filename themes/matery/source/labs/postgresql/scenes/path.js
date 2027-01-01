'use strict';
// 同名表解析 —— 轨迹逻辑
module.exports = function run(n, count, step) {
      const schemas=['app','public','archive'], tables=schemas.slice(0,count);
      const path=[['app','public'],['public','app'],['public']][n];
      const state={'有 t 的 schema':tables.join(', ')||'无','有效候选':path.join(' → '),'检查':'—','结果':'待定'};
      step(0,'生成候选列表',n===2?'app 没有 USAGE，被跳过。':'只列出可能命中的路径项。',state);
      for (const schema of path) {
        state['检查']=schema;
        const hit=tables.includes(schema);
        step(1,'查找 '+schema+'.t',hit?'找到了对应的关系 OID。':'此处没有 t。',state);
        if (hit) { state['结果']=schema; break; }
      }
      if (state['结果']==='待定') state['结果']='没有找到';
      step(2,'解析结束','不会为了找同名表而搜索路径之外的 schema。',state);
      return state['结果'];
    };
