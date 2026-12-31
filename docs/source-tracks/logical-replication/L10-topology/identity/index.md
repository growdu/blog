---
date: 2026-12-29 15:03:00
author: growdu
description: "分别核验复制登录角色、订阅所有者、目标表所有者和 RLS，避免用管理员实验掩盖权限问题。"
tags:
  - PostgreSQL
  - 逻辑复制
---

# 谁在读取源表，谁在写入目标表

分别核验复制登录角色、订阅所有者、目标表所有者和 RLS，避免用管理员实验掩盖权限问题。

[交互推演](/labs/logical-replication/#roles) · PostgreSQL 18.7 · L10 第 4 讲

## 同一张订单表的三道检查

| 时刻 | 身份 | 需要核对 |
| --- | --- | --- |
| 复制连接 | 源端登录角色 | LOGIN、REPLICATION、数据库访问与认证规则 |
| 初始 COPY | 同一连接角色 | 模式访问、表 SELECT、行级安全策略 |
| 目标写入 | 默认切换为目标表所有者 | 订阅所有者能否切换及实际执行身份 |

在测试库用已有角色检查，不需要打印连接串。

```sql
SELECT current_user,rolreplication,rolbypassrls
FROM pg_roles WHERE rolname=current_user;
SELECT has_schema_privilege(current_user,'public','USAGE'),
       has_table_privilege(current_user,'public.stock','SELECT'),
       row_security_active('public.stock');
```

```mermaid
flowchart LR
 A[建立连接] --> B[读源表]
 B --> C[映射关系]
 C --> D{run_as_owner}
 D -->|false| E[切换到表所有者]
 D -->|true| F[订阅所有者执行]
```

## 用非管理员复核

PG18 创建订阅需要数据库 CREATE 和 pg_create_subscription 的相应权限。默认 run_as_owner=false 时，还要核对能否 SET ROLE 到目标所有者。开启该选项会改变执行身份，要重新评估目标对象、触发器与信任关系。

在源端分别以实际连接角色和表所有者读取同一测试键。RLS 生效时，检查初始复制看到的范围。若要求检测策略变化并停止，而非接受策略过滤，可评估连接的 row_security=off 行为，它不会授予绕过 RLS 的权限。

生产连接限定来源、数据库与角色，使用加密连接和受控凭据配置。示例脚本使用私有套接字的隔离环境。参见 [PG18 权限说明](https://www.postgresql.org/docs/18/logical-replication-security.html)。

## 源码对照

- [src/backend/commands/subscriptioncmds.c:CreateSubscription](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/commands/subscriptioncmds.c#L565)
- [src/backend/replication/logical/worker.c:apply_handle_insert](https://github.com/postgres/postgres/blob/fc1dbe144d265f61bab632b1ea8aec598f68780a/src/backend/replication/logical/worker.c#L2446)

[一对多和多对一怎样分配槽](../fan/index.md)　·　[返回 L10](/learning/logical-replication/L10/)
