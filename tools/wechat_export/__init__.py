"""微信公众号导出器（`tools/export-wechat.py` 的实现包）。

设计依据：`design/微信公众号适配器设计.md`（收束自
`design/docs适配微信公众号方案.md`）。只生成待人工导入的发布包，
不连接公众号、不上传、不发布。

模块分工（见设计 §3）：

- `model`      数据对象与诊断
- `metadata`   知识树 JSON 加载、校验、选择与排序
- `docsource`  与 sync-hexo 共用的母稿解析纯函数（仓库根 tools/ 下）
- `markdown`   front matter + Markdown AST → 公众号 HTML
- `assets`     图片/链接的解析、仓库边界校验与拷贝
- `budget`     字数统计与分篇建议
- `render`     HTML 外壳、导读页、manifest/report/README 写出
"""

from __future__ import annotations

GENERATOR_VERSION = "0.1.0"
MANIFEST_SCHEMA_VERSION = 1
