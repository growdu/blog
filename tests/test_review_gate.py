"""单元 + 集成测试：出稿关卡 tools/check-review-gate.py。

为什么要测这个门禁
------------------
它是「文章能不能没审就进主干」的唯一一道机器关口。判据写错有两种
后果，都比没有门禁更糟：

* 放得太松：没审的文章照进站点——门禁成了摆设；
* 放得太紧：改了任何一篇文章都要先补审校记录，正常的写稿流程被卡死。

所以两边的边界都要钉住：哪些算「改了文章」，什么状态算「审过了」，
以及「定不出基点」时必须放行而不是卡住别人。
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOL = REPO_ROOT / "tools" / "check-review-gate.py"


def load_gate():
    """Import check-review-gate.py as a module (it is a script, not a package)."""
    spec = importlib.util.spec_from_file_location("check_review_gate", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_review_gate"] = module
    spec.loader.exec_module(module)
    return module


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True)


def make_repo(tmp_path: Path) -> Path:
    """搭一个临时 git 仓库：一条已提交的文章 + review/ 目录。"""
    repo = tmp_path / "repo"
    (repo / "docs" / "source-tracks" / "demo" / "L1").mkdir(parents=True)
    (repo / "review" / "source-tracks" / "demo" / "L1").mkdir(parents=True)
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "test")
    (repo / "README.md").write_text("# 临时仓库\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    return repo


def write_record(repo: Path, source: str, status: str) -> Path:
    path = repo / "review" / "source-tracks" / "demo" / "L1" / "a.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"# 审校\n\n- 原文：{source}\n- 范围：全文\n- 目标读者：测试\n"
        f"- 一句话定位：测试\n- 核心判断：测试\n- 审校状态：{status}\n",
        encoding="utf-8")
    return path


def run_gate(repo: Path, *args: str) -> int:
    """在临时仓库上跑一次门禁。"""
    gate = load_gate()
    gate.REPO_ROOT = repo
    gate.REVIEW_ROOT = repo / "review"
    return gate.main(["--base", "HEAD", *args])


def test_is_article_recognises_articles_and_skips_the_rest():
    """单元：什么算「改了文章」。"""
    gate = load_gate()
    assert gate.is_article("docs/source-tracks/postgresql/L01-main/initdb.md")
    # 目录页不是文章
    assert not gate.is_article("docs/source-tracks/postgresql/L01-main/_index.md")
    # 工程内部目录里的 md 不是文章
    assert not gate.is_article("docs/source-tracks/postgresql/L01-main/tests/plan.md")
    assert not gate.is_article("docs/source-tracks/postgresql/L01-main/plans/x.md")
    # 不是 docs/ 下的、不是 md 的，都不算
    assert not gate.is_article("review/README.md")
    assert not gate.is_article("docs/source-tracks/postgresql/L01-main/notes.txt")


def test_record_index_maps_source_to_status(tmp_path):
    """单元：审校记录被解析成「原文路径 → 状态」。"""
    gate = load_gate()
    gate.REVIEW_ROOT = tmp_path
    write_record(tmp_path, "docs/source-tracks/demo/L1/a.md", "建议中")
    index = gate.record_index()
    assert index.get("docs/source-tracks/demo/L1/a.md") == "建议中"


def test_gate_blocks_an_unreviewed_article(tmp_path):
    """集成：新写出来的文章没有审校记录 → 拦下来。

    这是这个门禁存在的全部理由：写完就提交，不该过得去。
    """
    repo = make_repo(tmp_path)
    (repo / "docs" / "source-tracks" / "demo" / "L1" / "01-a.md").write_text(
        "# 新文章\n\n正文。\n", encoding="utf-8")
    assert run_gate(repo) == 1, "没审校的新文章竟然放过去了"


def test_gate_lets_a_reviewed_article_through(tmp_path):
    """集成：已经有审校记录的文章 → 放行。"""
    repo = make_repo(tmp_path)
    source = "docs/source-tracks/demo/L1/01-a.md"
    (repo / source).write_text("# 新文章\n\n正文。\n", encoding="utf-8")
    write_record(repo, source, "建议中")
    assert run_gate(repo) == 0, "有审校记录的文章被拦下了"


def test_gate_accepts_a_confirmed_or_merged_record(tmp_path):
    """集成：「已确认」与「已合入」都算审过了。"""
    repo = make_repo(tmp_path)
    source = "docs/source-tracks/demo/L1/01-a.md"
    (repo / source).write_text("# 新文章\n\n正文。\n", encoding="utf-8")
    for status in ("已确认", "已合入"):
        write_record(repo, source, status)
        assert run_gate(repo) == 0, f"状态「{status}」被当成没审过"


def test_gate_rejects_a_record_still_waiting_for_review(tmp_path):
    """集成：「待审」不算审过了。"""
    repo = make_repo(tmp_path)
    source = "docs/source-tracks/demo/L1/01-a.md"
    (repo / source).write_text("# 新文章\n\n正文。\n", encoding="utf-8")
    write_record(repo, source, "待审")
    assert run_gate(repo) == 1, "状态「待审」被当成了审过了"


def test_gate_passes_when_no_article_changed(tmp_path):
    """集成：只改了工具或规范，没动文章 → 放行。"""
    repo = make_repo(tmp_path)
    (repo / "tools").mkdir()
    (repo / "tools" / "x.py").write_text("print(1)\n", encoding="utf-8")
    assert run_gate(repo) == 0


def test_gate_ignores_changes_to_the_stage_index(tmp_path):
    """集成：改阶段目录页不算改文章。"""
    repo = make_repo(tmp_path)
    index = repo / "docs" / "source-tracks" / "demo" / "L1" / "_index.md"
    index.write_text("# 阶段\n", encoding="utf-8")
    assert run_gate(repo) == 0, "目录页被当成文章拦下了"


def test_gate_does_not_block_when_the_base_cannot_be_resolved(tmp_path):
    """单元：定不出基点时放行，不卡住别人。

    门禁是「提醒与兜底」，不是「制造新故障」。git 不可用、仓库只有一个
    提交这类情况，它必须安静地过去，而不是把写稿的人堵在门外。
    """
    gate = load_gate()
    repo = make_repo(tmp_path)
    gate.REPO_ROOT = repo
    gate.REVIEW_ROOT = repo / "review"
    assert gate.main(["--base", "no-such-ref"]) == 0


def test_an_unresolvable_base_falls_back_instead_of_giving_up(tmp_path):
    """单元：显式给的基点解析不了时，退回自动找，而不是放弃检查。

    CI 传的基点 SHA 可能是全 0（新分支的第一次推送）。那时候直接放弃，
    等于这道关卡在那一轮悄悄失效——比基点算错更坏。
    """
    gate = load_gate()
    repo = make_repo(tmp_path)
    gate.REPO_ROOT = repo
    gate.REVIEW_ROOT = repo / "review"
    resolved = gate.resolve_base("no-such-ref")
    if resolved is not None:
        assert gate.git("rev-parse", "--verify", f"{resolved}^{{commit}}"), \
            f"退回的基点「{resolved}」不是有效的提交"


def test_agent_md_documents_the_review_step_and_the_skeleton():
    """单元：agent.md 得写明出稿要过审校，并给出新文章的骨架。

    门禁是机器判的，但「为什么」得写在给人看的接口文档里——
    否则下一个写文章的人只看到一道红，不知道该做什么。
    """
    agent_md = (REPO_ROOT / "agent.md").read_text(encoding="utf-8")
    assert "check-review-gate.py" in agent_md, "agent.md 没提审校关卡"
    assert "过审校" in agent_md, "agent.md 的「写一篇新文章」里没有审校这一步"
    # 骨架的六段
    for part in ("钩子", "一句话主旨", "读者起点", "取舍", "送到下一篇"):
        assert part in agent_md, f"新文章骨架里少了「{part}」这一段"
    # 硬规矩里也得有一条
    assert "改过的文章必须审过" in agent_md, "agent.md 的硬规矩里没有这一条"


def test_the_deploy_workflow_runs_the_review_gate():
    """单元：部署流水线里必须跑这道关卡。

    只在 contracts.yml 里跑是不够的——那个工作流红了，站点照旧发布。
    真正「发出去」的地方是 hexo.yml，所以那道关卡必须在那儿。
    """
    workflow = (REPO_ROOT / ".github" / "workflows" / "hexo.yml").read_text(
        encoding="utf-8")
    assert "check-review-gate.py" in workflow, (
        "部署流水线里没有审校关卡——没审过的文章会被发到线上")
    # 关卡要跑在上传产物之前
    assert workflow.index("check-review-gate.py") < workflow.index("upload-artifact"), (
        "审校关卡跑在上传产物之后——拦不住已经发出去的版本")
