"""data/ 配置文件 JSON Schema v0 与探针测试（构建系统重构阶段 0）。

**为什么要有这组测试**：《构建系统重构详细设计》§5.1 把
``src/blog_builder/schemas/`` 定为「每类被引擎加载的 data 配置文件一份
JSON Schema」的家，§10 阶段 0 要求 schema 从现状字段反推、允许 unknown
字段（v0 政策：未知字段将来报 warning 而非 error）。这份 schema 是
PR-2 配置加载器（``config.py``）的输入契约——加载器按它读文件，
loader 写出来之前先有一份能对现状全绿的基线。

**这里守的是三件事**：

1. **schema 文件本身合法**：schema 写坏了（JSON 语法、Draft 2020-12
   不认识的关键字）会让后续所有校验静默失真，先验 schema 自己；
2. **现状数据全绿**：data/ 下每个被引擎加载的文件都能通过自己的
   schema——如果红了，按 v0 政策收紧的是 schema 不是数据；
   错误一次全部收集再断言（详设 §5.1：validate 不因一个文件失败而
   跳过其余文件），报错带文件路径与 jsonschema 错误路径，方便直接
   跳到出事的字段；
3. **映射表完备**：``schemas/README.md`` 的映射表是「文件 → schema」
   的唯一登记处。data/ 下出现任何既不在映射表、也不在显式排除表里的
   新 JSON，测试立刻红——新配置文件漏配 schema 不许静默进库
   （详设 §5.1 的加载清单是闭集；pgvector-opclasses.json 与
   migration/** 是显式排除项，postgresql-substages.json 同样不在
   加载清单里）。

schema 的字段级语义出处与 v0 严格度政策见
``src/blog_builder/schemas/README.md``。

放 ``tests/engine/``：这是引擎单测目录（详设 §3.1/§11.1），
随 hexo.yml 新增的引擎单测步进 CI。
"""

from __future__ import annotations

import fnmatch
import json
from pathlib import Path

import jsonschema

REPO = Path(__file__).resolve().parents[2]
SCHEMA_DIR = REPO / "src" / "blog_builder" / "schemas"
DATA_DIR = REPO / "data"
README = SCHEMA_DIR / "README.md"

#: README 里两张表的标题——解析以它们为锚点，表挪位置不用改测试。
MAPPING_HEADER = "## 数据文件 → schema 映射表"
EXCLUDE_HEADER = "## 显式排除项"

#: 显式排除项（详设 §5.1：不在引擎加载范围内）。README 的排除表必须
#: 逐条列出它们；data/ 下任何 JSON 命中不了映射表时，必须命中这里。
EXPECTED_EXCLUSIONS = [
    "data/pgvector-opclasses.json",
    "data/postgresql-substages.json",
    "data/migration/**",
]


def _read(path: Path) -> str:
    return Path(path).read_text(encoding="utf-8")


def _parse_table_rows(text: str, header: str) -> list[list[str]]:
    """取 README 某个小节里表格行的单元格（跳过表头与分隔行）。"""
    rows: list[list[str]] = []
    in_section = False
    for line in text.splitlines():
        if line.startswith("## "):
            in_section = line.strip().startswith(header)
            continue
        if not in_section or not line.strip().startswith("|"):
            continue
        cells = [c.strip().strip("`") for c in line.strip().strip("|").split("|")]
        # 跳过表头行与分隔行（两表的表头首格都是「数据文件」）。
        if len(cells) < 2 or cells[0] == "数据文件" or set(cells[0]) <= {"-", " ", ":"}:
            continue
        rows.append(cells)
    return rows


def _load_mapping() -> list[tuple[str, str]]:
    """README 映射表 → [(data 路径或 glob, schema 文件名)]。"""
    rows = _parse_table_rows(_read(README), MAPPING_HEADER)
    assert rows, "README 映射表解析为空——表格格式被改坏了？"
    pairs = [(cells[0], cells[1]) for cells in rows]
    for data_ref, schema_name in pairs:
        assert data_ref.startswith("data/"), f"映射表条目应以 data/ 开头：{data_ref}"
        assert schema_name.endswith(".schema.json"), (
            f"映射表条目应指向本目录的 schema 文件：{data_ref} -> {schema_name}"
        )
    return pairs


def _load_exclusions() -> list[str]:
    """README 排除表 → [data 路径或 glob]。"""
    rows = _parse_table_rows(_read(README), EXCLUDE_HEADER)
    assert rows, "README 排除表解析为空——表格格式被改坏了？"
    return [cells[0] for cells in rows]


def _matches(ref: str, rel_path: str) -> bool:
    """data 路径引用（精确或 glob）是否命中相对仓库根的文件路径。"""
    if ref.endswith("/**"):
        # "data/migration/**"：目录下任何深度的文件都算。
        prefix = ref[: -len("/**")]
        return rel_path == prefix or rel_path.startswith(prefix + "/")
    return fnmatch.fnmatchcase(rel_path, ref)


def _mapped_files(mapping: list[tuple[str, str]]) -> dict[str, list[str]]:
    """展开映射表：{相对路径: [schema 文件名]}。"""
    files: dict[str, list[str]] = {}
    for data_ref, schema_name in mapping:
        hits = [
            str(p.relative_to(REPO))
            for p in sorted(DATA_DIR.rglob("*.json"))
            if _matches(data_ref, str(p.relative_to(REPO)))
        ]
        assert hits, f"映射表条目没有命中任何文件：{data_ref}（文件被挪走了？）"
        for rel in hits:
            files.setdefault(rel, []).append(schema_name)
    return files


def test_schema_files_are_valid_json_schema() -> None:
    """每个 schema 文件本身是合法的 Draft 2020-12 JSON Schema。

    schema 自身坏掉（关键字拼错、$ref 指向不存在的定义、JSON 语法错）
    的后果不是测试红，而是 jsonschema 校验静默失真或抛非预期异常——
    那会让 PR-2 的 loader 建立在一份谁也没验过的契约上。
    """
    problems: list[str] = []
    schema_paths = sorted(SCHEMA_DIR.glob("*.schema.json"))
    assert schema_paths, "schemas/ 目录里没有任何 .schema.json"
    for path in schema_paths:
        try:
            schema = json.loads(_read(path))
        except json.JSONDecodeError as exc:
            problems.append(f"{path.relative_to(REPO)}: 不是合法 JSON：{exc}")
            continue
        try:
            jsonschema.validators.validator_for(schema).check_schema(schema)
        except jsonschema.SchemaError as exc:
            problems.append(f"{path.relative_to(REPO)}: 不是合法 JSON Schema：{exc}")
    assert not problems, "有 schema 文件不合法：\n" + "\n".join(problems)


def test_all_data_files_validate_against_their_schema() -> None:
    """现状 8 类 data 配置文件全部通过自己的 schema。

    v0 政策（详设 §5.1）：允许 unknown 字段，所以现状就该全绿；红了
    说明 schema 比现状数据严——收紧的是 schema 不是数据。错误一次全部
    收集再断言，不 fail-fast：单文件失败不该遮住其余文件的问题。
    """
    mapping = _load_mapping()
    mapped = _mapped_files(mapping)
    validators: dict[str, jsonschema.protocols.Validator] = {}
    for _, schema_name in sorted(set(mapping)):
        schema = json.loads(_read(SCHEMA_DIR / schema_name))
        validators[schema_name] = jsonschema.validators.validator_for(schema)(schema)

    failures: list[str] = []
    for rel in sorted(mapped):
        instance = json.loads(_read(REPO / rel))
        for schema_name in mapped[rel]:
            for err in sorted(
                validators[schema_name].iter_errors(instance), key=lambda e: e.json_path
            ):
                failures.append(
                    "{} [schema: {}] 字段路径 {}: {}".format(
                        rel, schema_name, err.json_path, err.message
                    )
                )
    assert not failures, (
        "有数据文件未通过 schema 校验（v0 政策：该收紧的是 schema）——\n"
        + "\n".join(failures)
    )


def test_mapping_covers_every_data_file() -> None:
    """data/ 下每个 JSON 都能落到「映射表」或「显式排除表」里。

    这是防漏配守卫：详设 §5.1 的加载清单是闭集，新增 data 配置文件
    必须先登记进 ``schemas/README.md`` 的映射表（并配 schema），或者
    明确进排除表。两者都不沾的文件会静默绕过引擎校验面——这正是
    本测试要拦的事。排除项（pgvector-opclasses.json、migration/**、
    postgresql-substages.json）必须显式出现在排除表里，且不得被任何
    映射条目覆盖。
    """
    mapping = _load_mapping()
    exclusions = _load_exclusions()
    mapped = _mapped_files(mapping)

    all_json = sorted(
        str(p.relative_to(REPO)) for p in DATA_DIR.rglob("*.json")
    )
    assert all_json, "data/ 下没有找到任何 JSON——目录结构被改了？"

    # 排除表必须逐条显式列出已知的排除项。
    for expected in EXPECTED_EXCLUSIONS:
        assert any(_matches(expected, e) or _matches(e, expected) for e in exclusions), (
            f"README 排除表缺少显式条目：{expected}（详设 §5.1 要求写明排除原因）"
        )

    problems: list[str] = []
    for rel in all_json:
        hit_schemas = mapped.get(rel)
        hit_exclusion = any(_matches(e, rel) for e in exclusions)
        if hit_schemas and hit_exclusion:
            problems.append(f"{rel} 同时出现在映射表与排除表里——两表互斥")
        elif not hit_schemas and not hit_exclusion:
            problems.append(
                f"{rel} 既不在 README 映射表也不在排除表里——"
                "新增 data 配置文件必须先登记 schema 或写明排除原因"
                "（详设 §5.1 加载清单）"
            )
    assert not problems, "映射表不完备：\n" + "\n".join(problems)

    # 已知排除项绝不能被映射表覆盖。
    for expected in EXPECTED_EXCLUSIONS:
        covered = [
            rel
            for rel in mapped
            if _matches(expected, rel)
        ]
        assert not covered, f"排除项被映射表覆盖了：{expected} -> {covered}"

    # 引擎加载面（映射表展开结果）至少要盖住详设 §5.1 点名的 8 类文件；
    # 类目缺了说明有人删了数据没同步设计。
    required_data = [
        "data/learning-path.json",
        "data/journey.json",
        "data/date-overrides.json",
        "data/redirects.json",
        "data/habits.json",
        "data/retired-taxonomy-paths.json",
        "data/knowledge/platform.json",
    ]
    for rel in required_data:
        assert rel in mapped, f"详设 §5.1 加载清单里的文件不在映射表：{rel}"
    knowledge_content = [rel for rel in mapped if rel.startswith("data/knowledge/content/")]
    assert len(knowledge_content) >= 260, (
        "knowledge/content/ 登记文件被大规模移除？现网 268 个（collections.json "
        "+ 19 collections + 124 series + 124 documents），映射表只展开到 "
        f"{len(knowledge_content)} 个"
    )
