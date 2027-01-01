'use strict';
// 连接执行 —— 轨迹逻辑
module.exports = function run(n, copies, step) {
      const left=[1,2,2,4],right=[...Array(copies).fill(2),3];
      let rows=0;
      const show=(line,action,reason,work)=>step(line,action,reason,{'左表':left.join(' '),'右表':right.join(' '),'当前操作':work,'已输出行数':rows});
      show(0,'读取输入','相同键可以对应多条不同的记录。','初始化');
      if (n===0) {
        for (const x of left) {
          for (const y of right) if (x===y) rows++;
          show(1,`外表键 ${x}`,'对当前外表行扫描一遍内表。','扫描右表');
        }
      } else if (n===1) {
        const buckets=new Map();
        for (const y of right) buckets.set(y,(buckets.get(y)||0)+1);
        show(2,'右表建表','本例仅计数，用每个桶内的行数代表匹配项。',`键 2：${buckets.get(2)||0} 行`);
        for (const x of left) {
          rows+=buckets.get(x)||0;
          show(2,`探测键 ${x}`,'访问该键对应的桶。','探测');
        }
      } else {
        let i=0,j=0;
        while (i<left.length && j<right.length) {
          const x=left[i],y=right[j];
          if (x<y) i++;
          else if (x>y) j++;
          else {
            const start=i,mark=j;
            while (left[i]===x) i++;
            while (right[j]===y) j++;
            rows+=(i-start)*(j-mark);
          }
          show(3,`对齐 ${x} 和 ${y}`,x===y?'展开两组行的所有组合。':'较小的键向前走。','归并');
        }
      }
      show(4,'连接完成','访问顺序不同，满足等值条件的行对相同。','结束');
      return rows;
    };
