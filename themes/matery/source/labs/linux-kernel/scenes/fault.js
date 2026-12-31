'use strict';
// 缺页分派 —— 轨迹逻辑
module.exports = function run(n, value, step) {
      const state={'访问方式':n===1?'写':'读','VMA':n===2?'文件映射':'匿名','PTE':'不存在','分派到':'待定','指向':'—'};
      step(0,'CPU 触发缺页异常',n===1?'error_code 带 X86_PF_WRITE，flags 里加上 FAULT_FLAG_WRITE。':'没有写标志，按读访问处理。',state);
      state['PTE']='仍为空';
      step(1,'逐级补页表','__handle_mm_fault 把 PGD 到 PTE 这一路建出来。',state);
      state['分派到']='do_pte_missing';
      step(2,'handle_pte_fault 判定','vmf->pte 为 NULL，PTE 这一级还没有表项。',state);
      state['分派到']=n===2?'do_fault':'do_anonymous_page';
      step(3,'do_pte_missing 看 VMA',n===2?'VMA 带 vm_ops，不是匿名映射。':'VMA 没有 vm_ops，vma_is_anonymous 成立。',state);
      if (n===2) {
        state['PTE']='页缓存页'; state['指向']='页缓存里的文件页';
        step(5,'do_fault 走读分支','不是写访问，落到 do_read_fault，由 filemap_fault 取页缓存里的文件页。',state);
      } else if (n===1) {
        state['PTE']='新匿名页'; state['指向']='新分配的匿名页';
        step(4,'分配新页','写访问不能给零页，alloc_anon_folio 向页分配器要一张清零的页。',state);
      } else {
        state['PTE']='零页（只读）'; state['指向']='零页';
        step(4,'映射零页','读访问不找页分配器，映射到全局零页。',state);
      }
      step(6,'PTE 生效，指令重试',n===0?'读到的是全 0，物理页一张都没分。':'映射建好，CPU 重新执行这条指令。',state);
      return state['指向'];
    };
