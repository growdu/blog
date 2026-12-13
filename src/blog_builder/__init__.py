"""blog_builder —— 博客构建引擎（仓库内 src 布局，详设 §3.1）。

迁移期（阶段 0–4）本包与 tools/ 旧脚本并存；阶段 5 起成为唯一构建入口。
模块接线以《design/构建系统重构详细设计.md》§3/§5 为准：
config（加载边界）→ content（发现/组织/关系）→ views（平台视图）
→ validate → plan（BuildPlan）→ adapters.hexo（输出适配）。
"""

__version__ = "0.1.0"
