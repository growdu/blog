---
title: "安全模块：LSM 与 SELinux"
description: "安全检查挂在内核对象上而不是系统调用上：LSM 钩子怎么声明与注册、一次 open 经过哪些检查点、capability 与 user namespace 怎么界定 root，以及 SELinux 的标签与策略怎么落地。"
cascade:
  categories:
    - 安全模块
tags:
  - 安全模块
---

# 安全模块：LSM 与 SELinux

LSM 不是系统调用过滤器。它把钩子挂在 inode、file、task、cred 这些内核对象上，
在 VFS、网络栈、进程管理真正动手之前问一句「这次操作允许吗」。
这一站讲的就是这些钩子从声明到生效的路径，以及 SELinux 怎么在钩子上叠一层标签策略。

## 本系列文章

- [22 LSM：一次系统调用的安全检查路径](./learning-path/22-LSM-一次系统调用的安全检查路径.md)
- [23 SELinux：标签、策略与强制访问控制](./learning-path/23-SELinux-标签策略与强制访问控制.md)
