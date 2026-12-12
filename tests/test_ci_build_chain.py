"""CI 构建链与 npm sync 链的**步骤对齐**守卫。

**为什么要有这条测试**
--------------------
2026-12-11 的部署事故：``73b8d885`` 把 ``build-knowledge.py runtime`` /
``pages`` 挂进了 ``package.json`` 的 ``sync`` 链，却没往
``.github/workflows/hexo.yml`` 里加对应步骤。CI 的快照缺失 →
文章页模板对 null 取下标抛异常 → **768 篇文章页全部渲染失败**
（hexo 对模板异常的行为是：打 ERROR、继续跑、留下空页/桩页 ——
构建命令本身退出码是 0！），最后由期号检查（check-episode-block）
在 6 期页面上撞出来，部署连挂八次。

这条测试把两份清单钉在一起：**npm sync 链里调用的每个 tools/*.py
都必须在 hexo 工作流里出现**。以后往 sync 链里加构建步骤、忘了 CI，
推送当场红，而不是等 CI 的渲染产物检查替你发现。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _sync_chain_tools() -> list[str]:
    """package.json ``sync`` 脚本里调用的 tools/*.py 清单（按出现顺序）。"""
    pkg = (REPO / "package.json").read_text(encoding="utf-8")
    m = re.search(r'"sync"\s*:\s*"([^"]+)"', pkg)
    assert m, "package.json 里没有 sync 脚本"
    return re.findall(r"tools/[A-Za-z0-9_./-]+\.py", m.group(1))


def test_every_sync_chain_step_exists_in_the_ci_workflow():
    """npm sync 链的每个构建步骤都必须在 CI 工作流里出现。

    CI 的构建步骤是 npm sync 的**手工影子**（工作流还要多做 podcast
    feed、patch-theme 这些 npm sync 没有的），所以只查这一个方向：
    sync 有的，CI 不能缺。
    """
    workflow = (REPO / ".github/workflows/hexo.yml").read_text(
        encoding="utf-8")
    missing = [t for t in _sync_chain_tools() if t not in workflow]
    assert not missing, (
        "npm run sync 里有、CI 工作流里没有的构建步骤：{} —— "
        "缺了它 CI 渲染的就是缺数据的空页（2026-12-11 事故的形状）".format(
            missing))


def test_sync_chain_actually_has_the_knowledge_steps():
    """这条守卫自己也不能是空转的：sync 链里得真有 knowledge 两步。

    2026-12-11 事故的修复就是把这两步同时补进 sync 链与 CI ——
    若哪天有人从 sync 链里删掉它们，这条测试会提醒：先想清楚
    文章页面包屑与系列独立页的数据从哪来。
    """
    tools = _sync_chain_tools()
    assert "tools/build-knowledge.py" in tools, (
        "sync 链里没有 build-knowledge.py —— 面包屑快照与系列页谁来生成？")
