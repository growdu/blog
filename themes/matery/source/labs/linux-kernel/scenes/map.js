'use strict';
// 符号在不在内核里 —— 轨迹逻辑
module.exports = function run(n, loaded, step) {
      const state={'源码里有定义':'是','编译产物':'—','lsmod 里的 ext4':'—','kallsyms 那一行':'—','能断到吗':'—'};
      step(0,'在源码树里搜到定义','rg 不看 CONFIG，函数就在 fs/ext4/file.c:785。',state);
      state['编译产物']=['ext4.o 链进 vmlinux','ext4.ko','不编译'][n];
      step(1,'读 fs/ext4/Makefile 那一行','obj-$(CONFIG_EXT4_FS) += ext4.o 决定它编不编、编成什么。',state);
      if (n===0) {
        state['lsmod 里的 ext4']='没有这一行';
        step(2,'试着 insmod','y 没有生成 .ko，insmod 无从下手。',state);
        state['kallsyms 那一行']='有，不带 [ext4]'; state['能断到吗']='能';
        step(3,'在 /proc/kallsyms 里查这个符号','built-in 符号来自内核自己的符号表，行尾不带方括号。',state);
        step(4,'在 gdb 里下断点','符号地址已知，断点能命中。',state);
        return '在 vmlinux 里';
      }
      if (n===1 && loaded) {
        state['lsmod 里的 ext4']='ext4 Live';
        step(2,'insmod ext4.ko','m 才生成了这个文件，加载后 /proc/modules 多一行。',state);
        state['kallsyms 那一行']='有，带 [ext4]'; state['能断到吗']='能';
        step(3,'在 /proc/kallsyms 里查这个符号','模块符号由 module_get_kallsym 现取，行尾带模块名。',state);
        step(4,'在 gdb 里下断点','模块已加载，地址已知。',state);
        return '在已加载的 ext4.ko 里';
      }
      state['lsmod 里的 ext4']='没有这一行';
      step(2,n===1?'没有 insmod':'试着 insmod',n===1?'.ko 躺在磁盘上，但没进内核。':'这个目录不参与编译，磁盘上也没有 ext4.ko。',state);
      state['kallsyms 那一行']='没有这一行'; state['能断到吗']='不能';
      step(3,'在 /proc/kallsyms 里查这个符号',n===1?'模块没加载，符号表里查不到它。':'内核里没有这个符号。',state);
      step(4,'在 gdb 里下断点',n===1?'gdb 只在 vmlinux 的符号里找它，找不到。':'源码里有、运行的内核里没有，断点无从下起。',state);
      return n===1?'在 ext4.ko 里但没加载':'连 ext4.ko 都不生成';
    };
