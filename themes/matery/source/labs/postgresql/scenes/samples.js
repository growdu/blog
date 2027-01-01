'use strict';
// 采样栈归因 —— 轨迹逻辑
module.exports = function run(n, child, step) {
      const state={'仅 A':8-child,'A → B':child,'其他':2,'A 计数':'—','B 计数':'—'};
      step(0,'按完整调用栈分桶','每个样本只进一个桶。',state);
      const a=n?8-child:8;
      state['A 计数']=a; state['B 计数']=child;
      step(1,'选择统计口径',n?'只归给采样时正在执行的函数。':'嵌套调用在父子两层各计一次。',state);
      const result=a===child?'一样多':a>child?'A':'B';
      step(2,'核对样本差值',`两者相差 ${Math.abs(a-child)} 个样本。`,state);
      return result;
    };
