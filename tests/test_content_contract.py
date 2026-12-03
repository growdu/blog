"""内容契约的长度上限，根级测试也得守住。

**背景**
------
`publish/spec/00` §4.1 给 front matter 的四个字段定了长度上限：

| 字段 | 上限 |
| --- | --- |
| `title` | 80 字 |
| `short_title` | 32 字 |
| `tldr` | 120 字 |
| `description` | 150 字 |

真正的闸门是 `tools/check-content-contract.py`，它跑在
**GitHub Actions 的 Contracts 工作流**里——不在根级 `tests/` 里。

2026-12-03 出了一次实打实的漏网：新增「pgvector 源码内核」赛道 10 篇，
其中 **8 篇的 `description` 写了 188~270 字**，全部超过 150。
根级 `tests/` 全绿（659 passed），本地 `pytest` 什么都没报，
是推上去之后 CI 的 Contracts 工作流红的：

    内容契约通过：650 个内容单元，0 违规。   ← 修完之后

**为什么根级要再守一道**
---------------------
CI 那道闸门是**最后一道**，不是第一道。等它红的时候，
提交已经推上去了，流水线已经挂了一次。

根级测试跑得快、跑得勤，是**该早失败的地方**。

**这个守卫怎么查**
-----------------
**不查 `source/_posts/`**——那是 `sync-hexo.py` 生成的产物，
被 gitignore 掉了（守卫断言的路径必须是入库事实）。
**直接查 `docs/` 全树**，那才是作者写的地方。

**阈值不从契约层 import**
------------------------
按仓库的规矩：阈值写成**字面量**，另配一条**漂移守卫**
断言契约层的常量与这里的字面量一致。
契约层改了上限而这里没跟上，漂移守卫就红，
逼着人做一次「要不要同步」的判断——而不是让阈值悄悄跟着跑。

**注入验红**
------------
改长一个 `description` → 红；
把契约层的 `description` 上限从 150 改成 200 → 漂移守卫红。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DOCS = REPO / "docs"

#: §4.1 的长度上限——**字面量**，不从 `publishkit.contract` import。
#: 漂移守卫在下面盯着契约层别偷偷改。
FIELD_MAX_CHARS = {
    "title": 80,
    "short_title": 32,
    "tldr": 120,
    "description": 150,
}

#: front matter 里的透传白名单（§4.1）。**不在白名单里的顶层字段会被丢弃**——
#: 写了也白写，所以这里只管白名单内的字段。
PASSTHROUGH_FIELDS = (
    "title",
    "short_title",
    "tldr",
    "description",
    "difficulty",
    "cover",
    "reprintPolicy",
    "kind",
    "platforms",
    "publish_on",
)

_FM_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n", re.DOTALL)
_SCALAR_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*):\s*(.*?)\s*$')


def _front_matter(path: Path) -> dict[str, str]:
    """读 front matter 里的**标量**字段。

    只取标量——`platforms` 是列表，列表字段另有校验
    （契约层那套要跑内容单元才跑得起来，根级这道只管长度）。
    """
    text = path.read_text(encoding="utf-8")
    match = _FM_RE.match(text)
    if not match:
        return {}
    fields: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if line.strip().startswith("#"):
            continue
        scalar = _SCALAR_RE.match(line)
        if not scalar:
            continue
        key, value = scalar.group(1), scalar.group(2)
        if value.startswith('"') and value.endswith('"') and len(value) >= 2:
            value = value[1:-1]
        elif value.startswith("'") and value.endswith("'") and len(value) >= 2:
            value = value[1:-1]
        fields[key] = value
    return fields


def _docs_files() -> list[Path]:
    return sorted(DOCS.rglob("*.md"))


def test_the_docs_tree_is_not_empty():
    """语料得在——空树让下面那些断言变成永远绿。"""
    files = _docs_files()
    assert len(files) > 100, "docs/ 语料异常少（%d 篇），长度守卫不可信" % len(files)


def test_no_article_description_exceeds_the_contract_limit():
    """**主断言**：`docs/` 全树的 `description` 不得超过 150 字。

    这是 2026-12-03 那次 CI 漏网的同一道检查，
    提前放到根级——推上去之前就该红。
    """
    offenders = []
    for path in _docs_files():
        description = _front_matter(path).get("description")
        if description is None:
            continue
        if len(description) > FIELD_MAX_CHARS["description"]:
            offenders.append(
                "%s：description %d 字，超过上限 %d 字"
                % (path.relative_to(REPO), len(description), FIELD_MAX_CHARS["description"])
            )

    assert not offenders, "front matter 超过内容契约的长度上限：\n  " + "\n  ".join(offenders)


def test_no_article_field_exceeds_any_contract_limit():
    """四个受长度约束的字段，一并守住。

    `title` 也在白名单里，超 80 字同样会被契约层拦下。
    """
    offenders = []
    for path in _docs_files():
        fields = _front_matter(path)
        for field, limit in FIELD_MAX_CHARS.items():
            value = fields.get(field)
            if value is None:
                continue
            if len(value) > limit:
                offenders.append(
                    "%s：%s %d 字，超过上限 %d 字"
                    % (path.relative_to(REPO), field, len(value), limit)
                )

    assert not offenders, "front matter 超过内容契约的长度上限：\n  " + "\n  ".join(offenders)


def test_the_limits_match_the_contract_layer():
    """**漂移守卫**：契约层的长度上限与这里的字面量必须一致。

    契约层改了上限而这里没跟上，这道就红——
    逼人做一次「要不要同步」的判断，而不是让上限悄悄跟着跑。

    契约层不是被测代码，所以这里 import 它来**比对**是可以的：
    被测的是 `docs/` 里的文章，契约层只是「另一份事实」。
    """
    import sys

    publish_dir = str(REPO / "publish")
    if publish_dir not in sys.path:
        sys.path.insert(0, publish_dir)
    from publishkit import contract

    contract_limits = contract._FIELD_MAX_CHARS
    for field, limit in FIELD_MAX_CHARS.items():
        assert field in contract_limits, (
            "契约层没有 %s 的长度上限了，这里还留着——规格变了？"
            % field
        )
        assert contract_limits[field] == limit, (
            "%s 的上限在契约层是 %d，这里写的是 %d——"
            "规格改了要两处一起改，并回头看一遍受影响的文章"
            % (field, contract_limits[field], limit)
        )


def test_the_contract_layer_actually_rejects_an_overlong_description():
    """**注入验红的自证**：契约层真的会把超长的 `description` 判为违规。

    这条不是装饰——它证明上面那道漂移守卫比对的确实是
    「会拦人的那个检查」。万一契约层改了实现、长度上限不再生效，
    这条会红，而漂移守卫还绿着。
    """
    import sys

    publish_dir = str(REPO / "publish")
    if publish_dir not in sys.path:
        sys.path.insert(0, publish_dir)
    from publishkit import contract

    violations = contract.validate_fields(
        {"description": "字" * (FIELD_MAX_CHARS["description"] + 1)}
    )
    assert violations, "契约层对超长 description 不再报违规——闸门失效了"

    ok = contract.validate_fields(
        {"description": "字" * FIELD_MAX_CHARS["description"]}
    )
    assert not ok, "契约层把刚好到上限的 description 也判了违规：%s" % ok


def test_the_passthrough_whitelist_matches_the_contract_layer():
    """白名单也要一致——不在白名单里的字段会被丢弃。

    根级守卫只在白名单内的字段上查长度。白名单如果变了，
    这里得跟着变，否则会出现「守卫查的字段根本不会被契约层管」
    这种假绿。
    """
    import sys

    publish_dir = str(REPO / "publish")
    if publish_dir not in sys.path:
        sys.path.insert(0, publish_dir)
    from publishkit import contract

    contract_fields = set(contract.PASSTHROUGH_FIELDS)
    for field in PASSTHROUGH_FIELDS:
        assert field in contract_fields, (
            "%s 不在契约层的透传白名单里了，这里还留着" % field
        )
