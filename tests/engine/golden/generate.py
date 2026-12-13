"""golden 快照生成 / 校验脚本（PR-1 · 详设 §10 阶段 0：冻结基线）。

**这个目录里钉的是什么**
--------------------
构建系统重构（详设 §10-3）要用 ``python -m blog_builder build`` 重写
整条 sync 链的输出，逐字节对照的唯一底账就是这里冻结的快照：

- ``source_manifest.json``：``source/`` 下**每个**文件 → sha256。
  键是 POSIX 风格相对路径（保留 ``source/`` 前缀），按路径排序；
  JSON 输出 ``ensure_ascii=False, indent=2, sort_keys=True`` + 尾部换行。
- ``data/``：``source/_data/`` 下全部 JSON 的逐字节副本
  （learning.json / habits.json / knowledge-breadcrumb.json，以实际为准）。

**怎么用**
----------
- 生成（写文件）::

      .venv/bin/python tests/engine/golden/generate.py

- 校验（不写任何文件）::

      .venv/bin/python tests/engine/golden/generate.py --check

  ``--check`` 重算当前 ``source/`` 清单与 sha，与已提交的快照比对：
  一致 exit 0；不一致 exit 1 并列出差异（新增 / 删除 / 哈希变化）；
  ``source/`` 不存在 exit 2（CI 单测跑在 sync 之前，没有产物，属环境缺失）。

**确定性纪律**
----------
脚本自身不得引入不确定性：不写时间戳、不依赖文件系统遍历顺序
（显式排序）、输出末尾固定单个换行。快照更新只允许出现在显式声明
行为变更的 PR 里（详设 §11.2 golden 回归），不许为过测试改脚本。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SOURCE_DIR = REPO / "source"
DATA_SOURCE_DIR = SOURCE_DIR / "_data"
GOLDEN_DIR = Path(__file__).resolve().parent
MANIFEST_PATH = GOLDEN_DIR / "source_manifest.json"
DATA_SNAPSHOT_DIR = GOLDEN_DIR / "data"

_CHUNK = 1024 * 1024


def _sha256(path: Path) -> str:
    """文件内容的 sha256 十六进制摘要（分块读取，不整载大文件）。"""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _iter_source_files() -> list[Path]:
    """``source/`` 下全部普通文件的确定性清单（排序后的绝对路径）。

    ``os.walk`` 的顺序依赖文件系统，必须显式排序（``followlinks=False``
    不跟随目录符号链接；当前 source/ 里也没有符号链接）。
    """
    found: list[Path] = []
    for root, dirnames, filenames in os.walk(SOURCE_DIR, followlinks=False):
        dirnames.sort()
        for name in filenames:
            candidate = Path(root) / name
            if candidate.is_file():
                found.append(candidate)
    return sorted(found)


def _manifest_key(path: Path) -> str:
    """清单键：相对仓库根的 POSIX 路径，保留 ``source/`` 前缀。"""
    return path.relative_to(REPO).as_posix()


def compute_manifest() -> dict[str, str]:
    """当前 ``source/`` 的 ``{POSIX 路径: sha256}`` 清单。"""
    return {_manifest_key(path): _sha256(path) for path in _iter_source_files()}


def _load_committed_manifest() -> dict[str, str]:
    raw = MANIFEST_PATH.read_text(encoding="utf-8")
    return json.loads(raw)


def _data_source_files() -> list[Path]:
    """``source/_data/`` 顶层的普通文件（以实际为准，排序）。"""
    return sorted(p for p in DATA_SOURCE_DIR.iterdir() if p.is_file())


def generate() -> int:
    """生成 / 刷新快照：清掉旧 data 副本，重写清单与三份 _data 副本。"""
    if not SOURCE_DIR.is_dir():
        print(f"错误：{SOURCE_DIR} 不存在，先跑 npm run sync 再生成快照", file=sys.stderr)
        return 2

    manifest = compute_manifest()
    text = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    MANIFEST_PATH.write_text(text, encoding="utf-8")

    # 先清空再复制，保证上一轮残留的副本不会让下一轮 --check 误报。
    shutil.rmtree(DATA_SNAPSHOT_DIR, ignore_errors=True)
    DATA_SNAPSHOT_DIR.mkdir(parents=True)
    copied = _data_source_files()
    for src in copied:
        shutil.copyfile(src, DATA_SNAPSHOT_DIR / src.name)

    print(f"清单：{len(manifest)} 个文件 -> {MANIFEST_PATH.relative_to(REPO)}")
    print(f"_data 副本：{', '.join(p.name for p in copied)} -> {DATA_SNAPSHOT_DIR.relative_to(REPO)}/")
    return 0


def check() -> int:
    """重算清单与 sha，与已提交快照比对；不写任何文件。"""
    if not SOURCE_DIR.is_dir():
        print(f"错误：{SOURCE_DIR} 不存在（CI 单测跑在 sync 之前属正常，本地请先 npm run sync）", file=sys.stderr)
        return 2

    committed = _load_committed_manifest()
    current = compute_manifest()

    added = sorted(set(current) - set(committed))
    removed = sorted(set(committed) - set(current))
    changed = sorted(k for k in set(committed) & set(current) if committed[k] != current[k])

    problems: list[str] = []
    if added:
        problems.append(f"新增文件（快照里没有，{len(added)} 个）：\n  " + "\n  ".join(added))
    if removed:
        problems.append(f"文件消失（source/ 里已不在，{len(removed)} 个）：\n  " + "\n  ".join(removed))
    if changed:
        lines = [f"  {path}: 快照={committed[path]} 现状={current[path]}" for path in changed]
        problems.append(f"哈希变化（{len(changed)} 个）：\n" + "\n".join(lines))

    # _data 副本本身也要逐字节对上当前 source/_data（清单比对只覆盖 source/ 磁盘现状）。
    expected_names = {p.name for p in _data_source_files()}
    snapshot_names = {p.name for p in DATA_SNAPSHOT_DIR.iterdir()} if DATA_SNAPSHOT_DIR.is_dir() else set()
    for name in sorted(expected_names - snapshot_names):
        problems.append(f"_data 副本缺失：data/{name}")
    for name in sorted(snapshot_names - expected_names):
        problems.append(f"_data 副本多余（source/_data/ 已没有）：data/{name}")
    for name in sorted(expected_names & snapshot_names):
        key = f"source/_data/{name}"
        if _sha256(DATA_SNAPSHOT_DIR / name) != current.get(key):
            problems.append(f"_data 副本与 source/ 现状不一致：data/{name}")

    if problems:
        print(f"golden 快照与 source/ 现状不一致（{len(problems)} 类差异）：")
        for item in problems:
            print(f"- {item}")
        return 1

    print(f"OK：source/ 清单与 golden 快照一致（{len(current)} 个文件，含 {len(expected_names)} 份 _data 副本）")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="golden 快照生成 / 校验（PR-1 · 详设 §10 阶段 0）")
    parser.add_argument("--check", action="store_true", help="只校验不写文件：与已提交快照比对，不一致 exit 1")
    args = parser.parse_args(argv)
    return check() if args.check else generate()


if __name__ == "__main__":
    sys.exit(main())
