'use strict';
// 两层地址转换 —— 轨迹逻辑
module.exports = function run(n, address, step) {
      const vpn=Math.floor(address/4), offset=address%4;
      const state={'虚拟页':vpn,'偏移 KiB':offset,'客体物理页':'—','宿主物理页':'—','宿主地址 KiB':'—'};
      step(0,'拆分页号和偏移','两层转换都保留页内偏移。',state);
      if (n===2 && vpn===1) {
        step(1,'客体缺页','第一层找不到目标页。',state); return '客体缺页';
      }
      const gpn=[5,2][vpn]; state['客体物理页']=gpn;
      step(1,'查询客体页表','得到的仍然是客体视角的物理页号。',state);
      if (n===1 && gpn===2) {
        step(2,'EPT violation','客体映射存在，但第二层没有相应映射。',state); return 'EPT violation';
      }
      state['宿主物理页']=gpn===5?11:9;
      step(2,'查询第二层页表','得到宿主机的页号。',state);
      state['宿主地址 KiB']=4*state['宿主物理页']+offset;
      step(3,'拼回页内偏移','虚拟地址跨页，物理地址未必连续。',state);
      return '访问宿主页';
    };
