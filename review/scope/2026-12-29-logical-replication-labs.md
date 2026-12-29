# 逻辑复制第六至十阶段验收

固定版本为 PostgreSQL 18.7，源码提交 `fc1dbe144d265f61bab632b1ea8aec598f68780a`。旧文章沿用原发布地址，L8 至 L13 在独立目录维护。

## 学习路径

13 个系列共 115 篇。各系列重点文章合计 50 篇，其中合集连续主线选取 40 篇。检查顺序时按系列编号的数值排序。每个系列均提供问题、动手任务、核对思路和实验入口。

## 可复查的观测

| 实验 | 本次观测 | 覆盖边界 |
| --- | --- | --- |
| capture.sh 与 consume.cjs | 三笔事务的变化依次为 IUDT、I、U，截断时报告缺少 COMMIT | 实测 pgoutput v1，离线读取，不发送 ACK |
| pg18-logical-failover.sh crash | 备库已有 102，旧主异常退出，切换后补齐 102 并继续写 103 | 未注入真实网络分区 |
| lost.sh | lost 和 wal_removed | 隔离实例主动制造 WAL 回收 |
| bidirectional.sh | 两边均得到 A、1、8 和 B、1、10 | 分站点写入，未验证同键冲突仲裁 |
| migrate.sh | PG14.25 到 PG18.7 复制 1、2，对齐序列后生成 3 | pg_upgrade 与 pg_createsubscriber 只核对源码及参数 |
| plugin/test.sh | 七项 TAP 通过，插桩实例出现三条长度 11 的日志 | 独立 PGXS 插件和临时内核构建 |

## 仓库根目录复查

安装仓库依赖并激活 Python 虚拟环境后执行以下命令。页面测试使用 Hexo 和 JSDOM，覆盖 UTF-8、旧锚点、搜索与跳转、所有分支前进和回退、513 个确认位置，以及文章和实验入口。页面动画展示教学状态，不连接数据库。线上缓存、真实浏览器布局和全站回归不在本次验证范围内。

```bash
npm run sync
python3 tools/build-knowledge.py validate --check-coverage
python3 -m pytest -q tests/test_learning_path.py tests/test_learning_path_tree.py
node tools/check-logical-lab.cjs
node tools/logical-replication/check-page.cjs
```

本次学习路径测试 66 项通过，实验台覆盖 30 个场景、86 个分支和默认配置下的 455 步。
