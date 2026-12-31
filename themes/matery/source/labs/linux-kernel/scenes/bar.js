'use strict';
// BAR 窗口背后是什么 —— 轨迹逻辑
module.exports = function run(n, reg, step) {
      const off=reg*4;
      const state={'BAR 号':['BAR0','BAR2','BAR5'][n],'映射':['ioremap_wc（写合并）','doorbell.cpu_addr（不可缓存）','ioremap（UC_MINUS）'][n],
        '偏移 B':off,'走的路径':'—','落点':'—'};
      step(0,'读这段 BAR 的资源','起止地址与标志位都取自 dev->resource[bar]，BAR 自己读不出窗口后面是什么。',state);
      step(1,'映射进内核地址空间',['孔径按写合并映射，适合大块顺序读写。','门铃槽位的内核地址来自显存里申请的 BO。','整块寄存器窗口只映射一次，各 IP 块只记段内偏移。'][n],state);
      if (n===2 && off>=32) {
        state['走的路径']='index/data 间接访问';
        step(3,'偏移超出寄存器窗口','reg*4 = '+off+' 不小于窗口长度 32，改走 amdgpu_reg_pcie_rd32。',state);
        state['落点']='BAR5 里的间接寄存器对';
        step(4,'窗口后面应答','间接访问仍然经由 BAR5 的映射：先写 index 再读 data。',state);
        return 'BAR5 里的间接寄存器对';
      }
      state['走的路径']=['直接访问孔径','writel 门铃槽位','readl(rmmio + '+off+')'][n];
      step(2,'按映射属性访问',['孔径是可预取的，读没有副作用。','门铃不可缓存，多写一次就是多投递一次任务。','寄存器有副作用，访问必须走 readl/writel。'][n],state);
      state['落点']=['显存（VRAM）','显存里的门铃区','GPU 寄存器'][n];
      step(4,'窗口后面应答',['孔径只是通往 VRAM 的一个窗口。','门铃区是显存里划出的一块，BAR2 只是开在上面的窗口。','这段窗口背后是 GPU 的寄存器。'][n],state);
      return state['落点'];
    };
