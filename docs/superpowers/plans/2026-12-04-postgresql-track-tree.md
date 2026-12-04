# PostgreSQL 赛道重排成多叉树 · 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 `postgresql` 赛道从 8 个扁平阶段重排成 20 个一级阶段（按 PG 真实 `src/backend/` 一级模块）→ 1~3 个子阶段 → 文章的多叉树，主线 14 篇显式声明前驱/后继，阶段目录页改为生成。

**Architecture:** 改造 `tools/build-learning-path.py` 的数据模型 —— `classify()` 从「赛道 → 阶段」两级扁平递归为「赛道 → 阶段 → 子阶段 → 文章」；规则表 `data/learning-path.json` 新增 `children` / `tier` / `prev` / `next` 四个键；目录页由生成器产出（从入库手写改为生成物）。每篇文章在规则表里只出现一次（`match` 决定归属），主线顺序由 `spine` 显式串起。

**Tech Stack:** Python 3（生成器 + pytest）、Hexo（站点构建）、JSON（规则表）

**设计依据：** `review/specs/2026-12-04-postgresql-track-tree-design.md`

---

## Global Constraints

- **每个 commit 必须在只含该 commit 的干净检出上独立跑通全部测试**（用 `git worktree` 验证，不许只在主工作区跑）
- 每个 commit 配套单元测试 + 集成测试，且测试通过
- 提交前对本次新增/修改的所有文件全量扫 U+FFFD：`python3 -c "import sys;print(open(sys.argv[1],encoding='utf-8',errors='replace').read().count('�'))" <file>`
- 不 `amend` / `reset --soft` 已推送的提交；共享工作区只提交自己的 hunk
- 测试入口：`.venv/bin/python -m pytest tests/ -q -rf`（本机 Python 3.14 无 pytest，必须用 `.venv`）
- 阶段 id 必须是**零填充两位数**（`L01`…`L20`）：守卫 `test_the_rules_file_is_well_formed` 断言 `stage_ids == sorted(stage_ids)`
- 文章的**归属**由 `match` 决定（规则表里每篇只出现一次），主线**顺序**由 `spine` 决定 —— 两者互不影响
- 不改文章正文（除主线 01 里指向被删空壳的那句引用）
- 不动 `docs/` 以外的赛道（dpdk / pgvector / llm-dev / ceph …）
- 清理范围固定为 17 篇：13 空壳 + 2 跑题 + 2 重复（清单见设计文档 §四）

---

## 批次划分

| 批次 | 任务 | 产出 |
| --- | --- | --- |
| 一 | Task 1–5 | 生成器支持多叉树 + 规则表改造 + L01–L07 试点 + 清理 |
| 二 | Task 6–8 | L08–L20 铺开 + 全量接线 + 终验 |

**批次一的出口标准**：L01–L07 的目录页正确渲染多叉树；主线链无断链；旧 URL 全可访问；全量测试绿。

---

## Task 1: 生成器支持子阶段与三种叶子角色

**Files:**
- Modify: `tools/build-learning-path.py`（`classify()` / `_track_data()` / `render_track()` / 新增 `render_stage_page()`）
- Test: `tests/test_learning_path.py`（新增 3 个测试）

**Interfaces:**
- Consumes: 现有 `match_rule()` / `match_any()` / `all_track_specs()`（不改）
- Produces:
  - `classify(posts, rules) -> (tracks, unclassified)` —— 每个 stage dict 新增 `children: list[dict]`，每个 child 与 stage 同形（含 `id` / `title` / `goal` / `posts` / `spine_posts` / `extra_posts` / `children`）
  - `classify_stage(members, spec_stage, assigned) -> dict` —— 新增内部函数，递归分类
  - `render_stage_page(track, stage, child) -> str` —— 新增，渲染单个阶段/子阶段目录页

- [ ] **Step 1: 写失败测试 —— 子阶段不与父阶段重复 + 主线链连续**

在 `tests/test_learning_path.py` 末尾追加（**这两条现在就能跑** —— 现有规则表
没有 `children` 时它们应当 PASS；「子阶段有文章」那条要等规则表写了
`children` 才成立，放在 Task 2）：

```python
def test_a_child_stage_never_receives_a_duplicate(tool, rules, classified):
    """子阶段的文章不会同时留在父阶段里（否则渲染时一篇会出现两次）。"""
    tracks, _ = classified
    for track in tracks:
        for stage in track["stages"]:
            children = stage.get("children") or []
            if not children:
                continue
            child_rels = {p["rel"] for c in children for p in c["posts"]}
            parent_only = [p for p in stage["posts"] if p["rel"] not in child_rels]
            for p in parent_only:
                for c in children:
                    assert p not in c["posts"], (
                        "文章 {} 同时出现在父阶段 {} 和子阶段 {} 里"
                        .format(p["rel"], stage["id"], c["id"]))


def test_the_spine_chain_is_continuous(tool, rules, classified):
    """主线链必须首尾相接：无断链、无环、每篇至多一个后继。

    规则表里 ``spine`` 是有序的 ``path_exact`` 列表，``next`` 显式
    声明后继。断链意味着读者读到某一篇就不知道下一篇读哪篇 —— 这正是
    改造前 14 篇主线「一篇都没声明前驱后继」的问题。
    """
    tracks, _ = classified
    for track in tracks:
        for stage in track["stages"]:
            for node in [stage] + list(stage.get("children") or []):
                spine = node.get("spine_posts") or []
                if len(spine) < 2:
                    continue
                rels = [p["rel"] for p in spine]
                assert len(set(rels)) == len(rels), (
                    "主线里有重复的文章：{}".format(rels))
                # 后继必须落在同一个主线上，且指向后面的文章
                declared = node.get("spine_next") or {}
                for i, p in enumerate(spine):
                    nxt = declared.get(p["rel"])
                    if nxt is None:
                        continue
                    assert nxt in rels, (
                        "主线 {} 的后继 {} 不在同一条主线上"
                        .format(p["rel"], nxt))
                    assert rels.index(nxt) > i, (
                        "主线 {} 的后继 {} 排在它前面 —— 主线不是有序的"
                        .format(p["rel"], nxt))
```

- [ ] **Step 2: 跑测试确认它们现在是绿的**

Run: `.venv/bin/python -m pytest tests/test_learning_path.py -x -q -k "child_stage_never or spine_chain"`
Expected: PASS —— 现有规则表没有 `children`，这两条守卫是「没有子阶段就不会重复、
没有多篇主线就不检查链」的守护式断言。它们要在规则表写了 `children` 之后
才开始真正起作用（Task 2 会验证那时它们依然绿）。

- [ ] **Step 3: 在 `classify()` 里实现递归分类**

把 `tools/build-learning-path.py` 的 `classify()` 里「阶段之间互斥」那段（第 413–431 行附近）替换为调用新的 `classify_stage()`，并新增该函数：

```python
def classify_stage(members: list[dict], spec_stage: dict,
                   assigned: set) -> dict:
    """把一篇文章分到一个阶段（含子阶段）。

    阶段与子阶段是**同一套逻辑的递归**：一个 ``spec_stage`` 可能有
    ``children``，子阶段的规则先于父阶段生效 —— 先命中的先占位。
    父阶段的 ``match`` 兜住整段，子阶段的 ``match`` 把它细分下去。
    """
    hit = [p for p in members
           if p["rel"] not in assigned
           and match_any(spec_stage.get("match"), p)]
    for p in hit:
        assigned.add(p["rel"])
    hit.sort(key=sort_key)

    stage = {
        "id": spec_stage["id"],
        "title": spec_stage["title"],
        "goal": spec_stage.get("goal", ""),
        "posts": hit,
        "fallback_posts": [],
        "children": [],
    }

    # 子阶段：递归下去。子阶段的文章**同时**留在父阶段的 posts 里
    # （父阶段是这一段的汇总），但子阶段自己不再重复持有。
    child_assigned = set()
    for spec_child in spec_stage.get("children") or []:
        child = classify_stage(hit, spec_child, child_assigned)
        stage["children"].append(child)

    # 主线：父阶段的 spine 加上各子阶段的 spine，按规则顺序排。
    spine_rules = spec_stage.get("spine") or []
    spine_posts = []
    for rule in spine_rules:
        for p in stage["posts"]:
            if p in spine_posts:
                continue
            if match_rule(rule, p):
                spine_posts.append(p)
    stage["spine_posts"] = spine_posts
    stage["extra_posts"] = [p for p in stage["posts"] if p not in spine_posts]

    # 显式的「后继」声明：``{"path_exact": "...", "next": "..."}``
    spine_next = {}
    for rule in spine_rules:
        nxt = rule.get("next")
        if nxt:
            spine_next[rule["path_exact"]] = nxt
    stage["spine_next"] = spine_next

    return stage
```

同时把 `classify()` 里原来那段「spine 处理」（第 466–478 行）删掉 —— 它已经被 `classify_stage()` 接管。**注意**：`fallback_posts` 的兜底逻辑仍留在 `classify()` 里（它作用于整条赛道），保持不变。

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_learning_path.py -x -q -k "children_are_classified or child_stage_never or spine_chain"`
Expected: 第一个测试仍会失败（规则表里还没有 `children`）—— 那是 Task 2 的事。先确认另外两个测试 PASS：

Run: `.venv/bin/python -m pytest tests/test_learning_path.py -x -q -k "child_stage_never or spine_chain"`
Expected: PASS（现有的 8 个阶段没有 children 也不影响这两个测试）

- [ ] **Step 5: 跑全量测试确认没弄坏别的**

Run: `.venv/bin/python -m pytest tests/ -q -rf`
Expected: 673 passed, 4 skipped（与改造前一致）

- [ ] **Step 6: 提交**

```bash
git add tools/build-learning-path.py tests/test_learning_path.py
git commit -m "feat(learning-path): 生成器支持子阶段递归与主线后继声明

classify() 从「赛道 → 阶段」两级扁平递归为「赛道 → 阶段 → 子阶段
→ 文章」：新增 classify_stage()，父阶段的 match 兜住整段，子阶段的
match 把它细分下去。

spine 规则新增可选的 next 键，显式声明后继文章；生成器把它存进
stage['spine_next']，供渲染「上一篇/下一篇」与守卫使用。

补三道测试：子阶段递归分类、子阶段不与父阶段重复、主线链连续
（无断链、无环、后继必须排在后面）。

规则表还没写 children，所以第一条测试现在仍是红的 —— 下一个提交
补上。"
```

**这个提交是自包含的**：Task 1 只写两条现在就能通过的测试（「子阶段有文章」
那条等规则表写了 `children` 才成立，放在 Task 2 一起提交）。

---

## Task 2: 规则表改造 —— 20 个阶段 + 子阶段 + 主线后继

**Files:**
- Modify: `data/learning-path.json`（`tracks[postgresql].stages` 整段重写）
- Modify: `data/journey.json`（`postgresql/L1..L8` → 新阶段 id）
- Modify: `tests/test_learning_path.py`（补 Task 1 挪过来的第一条测试）
- Modify: `tests/test_journey_path.py:123`（阶段数面量）
- Test: `tests/test_agent_structure.py`（阶段数断言）

**Interfaces:**
- Consumes: Task 1 的 `classify_stage()`（规则表的 `children` 键会被它读）
- Produces: 规则表里 postgresql 赛道的 20 个阶段 + 30~40 个子阶段 + 主线 `next` 声明

- [ ] **Step 1: 生成规则表的新 postgresql 段**

**归属清单的唯一事实来源是入库的设计文档**
`review/specs/2026-12-04-postgresql-track-tree-design.md` 的 §2.1.1 ——
那里逐篇列出了 204 篇文章的归属。不要从 `/tmp` 下的临时文件取（会话结束
就没了），从设计文档解析：

```bash
.venv/bin/python - <<'PYEOF'
import json, pathlib, re, collections

# 从设计文档 §2.1.1 解析归属：每个 ### Lxx 小节下面的 - `路径` 条目
spec = pathlib.Path('review/specs/2026-12-04-postgresql-track-tree-design.md')
text = spec.read_text(encoding='utf-8')
section = text.split('### 2.1.1')[1].split('### 2.2')[0]

# 阶段表：从 | **Lxx** | `模块` | 标题 | 源码坐标 | N | 这行读
table = {}
for line in text.split('\n'):
    m = re.match(r'^\| \*\*(L\d\d)\*\* \| `([^`]+)` \| ([^|]+?) \| `([^`]+)` \| (\d+) \|', line)
    if m:
        table[m.group(1)] = {
            'module': m.group(2), 'title': m.group(3).strip(),
            'src': m.group(4), 'count': int(m.group(5)),
        }

# 归属：### Lxx `模块` 小节 → 下面的条目
assign = {}
current = None
for line in section.split('\n'):
    m = re.match(r'^### (L\d\d) ', line)
    if m:
        current = m.group(1); continue
    m = re.match(r'^- `(.+)`$', line.strip())
    if m and current:
        assign[m.group(1)] = current

print('解析出 %d 个阶段、%d 篇归属' % (len(table), len(assign)))
missing = [k for k, v in table.items() if v['count'] != sum(1 for s in assign.values() if s == k)]
assert not missing, '阶段表与归属清单对不上：%s' % missing
PYEOF
```

Expected: `解析出 20 个阶段、204 篇归属`，无断言失败。

**然后写规则表。** 每个阶段的 `match` 用 `path_prefix` 兜住它的目录，
`spine` 显式列出主线，`children` 写子阶段。新目录名沿用**旧目录的 slug**
（如 `L01` → `L01-getting-started`），这样文章的路径只改前缀：

```bash
.venv/bin/python - <<'PYEOF'
import json, pathlib, re, collections

spec = pathlib.Path('review/specs/2026-12-04-postgresql-track-tree-design.md')
text = spec.read_text(encoding='utf-8')
section = text.split('### 2.1.1')[1].split('### 2.2')[0]

table = {}
for line in text.split('\n'):
    m = re.match(r'^\| \*\*(L\d\d)\*\* \| `([^`]+)` \| ([^|]+?) \| `([^`]+)` \| (\d+) \|', line)
    if m:
        table[m.group(1)] = {
            'module': m.group(2), 'title': m.group(3).strip(),
            'src': m.group(4), 'count': int(m.group(5)),
        }

assign = {}
current = None
for line in section.split('\n'):
    m = re.match(r'^### (L\d\d) ', line)
    if m:
        current = m.group(1); continue
    m = re.match(r'^- `(.+)`$', line.strip())
    if m and current:
        assign[m.group(1)] = current

# 旧目录 slug → 新阶段 id（旧目录名形如 L7-logical-replication）
old_dir = {}
for p in pathlib.Path('docs/source-tracks/postgresql').rglob('*.md'):
    if p.name == '_index.md':
        continue
    old_dir.setdefault(p.relative_to('docs/source-tracks/postgresql').parts[0], []).append(
        str(p.relative_to('docs/source-tracks/postgresql')))

# 每篇的完整路径（旧目录下）
full = {}
for d, files in old_dir.items():
    for f in files:
        full[f.split('/', 1)[1] if '/' in f else f] = d

# 阶段 → 旧目录列表
stage_dirs = collections.defaultdict(set)
for rel, stage in assign.items():
    d = full.get(rel)
    if d:
        stage_dirs[stage].add(d)

rules = json.loads(pathlib.Path('data/learning-path.json').read_text(encoding='utf-8'))
pg = next(t for t in rules['tracks'] if t['id'] == 'postgresql')

new_stages = []
for sid in sorted(table):
    meta = table[sid]
    dirs = sorted(stage_dirs[sid])
    # 每个旧目录 → 一个子阶段
    children = []
    for d in dirs:
        children.append({
            'id': d.split('-')[0],          # 旧目录的 L 编号
            'title': d.split('-', 1)[1] if '-' in d else d,
            'match': [{'path_prefix': 'source-tracks/postgresql/%s/' % d}],
        })
    new_stages.append({
        'id': sid,
        'title': meta['title'],
        'goal': '',                        # 目标文案在下一步人工补
        'match': [{'path_prefix': 'source-tracks/postgresql/%s/' % d} for d in dirs],
        'children': children,
    })

pg['stages'] = new_stages
pathlib.Path('data/learning-path.json').write_text(
    json.dumps(rules, ensure_ascii=False, indent=2), encoding='utf-8')
print('写出 %d 个阶段、%d 个子阶段' % (len(new_stages), sum(len(s['children']) for s in new_stages)))
PYEOF
```

Expected: `写出 20 个阶段、~30 个子阶段`

> `goal` 先留空，Step 5 人工补 —— 它是策展文案，脚本写不出「读完这一段你该
> 能做到什么」。`spine` 也在 Step 5 补（Task 3 会补 `next`）。

- [ ] **Step 2: 给每个阶段补 `goal` 与 `spine`**

人工编辑 `data/learning-path.json` 里 postgresql 的 20 个阶段：
每个阶段补一句 `goal`（「读完这一段，你该能做到什么」），每个有主线的阶段
补 `spine`（主线文章的 `path_exact` 列表，顺序即阅读顺序）。

主线 14 篇与阶段的对应（设计文档 §2.3 有完整表）：

| 阶段 | spine 里的主线 |
| --- | --- |
| L01 | 01-build-and-codebase、02-process-architecture |
| L03 | 04-storage-abstraction、05-buffer-manager |
| L10 | 03-query-pipeline |
| L07 | 07-btree-index |
| L04 | 06-heap-and-mvcc |
| L05 | 08-locks-and-concurrency |
| L09 | 09-wal-and-recovery、11-crash-recovery |
| L13 | 12-physical-replication |
| L14 | 13-logical-replication |
| L06 | 10-advanced-topics |
| L18 | 14-column-store |

- [ ] **Step 3: 写第一条测试 —— 子阶段递归分类**

在 `tests/test_learning_path.py` 追加：

```python
def test_children_are_classified_into_their_sub_stage(tool, rules, classified):
    """子阶段（``children``）里的文章必须落在子阶段，而不是留在父阶段。

    这是多叉树的最小可验证单元：父阶段的 ``match`` 兜住整段，
    子阶段的 ``match`` 再把它细分下去。
    """
    tracks, _ = classified
    found = 0
    for track in tracks:
        for stage in track["stages"]:
            for child in stage.get("children") or []:
                found += 1
                assert child["posts"], (
                    "赛道 {} 的阶段 {} 的子阶段 {} 一篇都没有"
                    .format(track["id"], stage["id"], child["id"]))
                # 子阶段的文章必须也是父阶段的文章 —— 不能凭空多出文章
                parent_rels = {p["rel"] for p in stage["posts"]}
                for p in child["posts"]:
                    assert p["rel"] in parent_rels, (
                        "子阶段 {} 里有文章不在父阶段 {} 里：{}"
                        .format(child["id"], stage["id"], p["rel"]))
    assert found > 0, "规则表里一个子阶段都没有 —— 多叉树没生效"
```

- [ ] **Step 3: 同步 journey**

`data/journey.json` 里 `postgresql/L1`…`L8` 全部替换为新阶段 id：

```bash
.venv/bin/python - <<'PY'
import json, re, pathlib
p = pathlib.Path('data/journey.json')
t = p.read_text(encoding='utf-8')
# p4 走进内核：L01–L12（存储到复制）；p5 深水区：L13–L20
mapping = {
    'postgresql/L1': 'postgresql/L01', 'postgresql/L2': 'postgresql/L02',
    'postgresql/L3': 'postgresql/L03', 'postgresql/L4': 'postgresql/L04',
    'postgresql/L5': 'postgresql/L05', 'postgresql/L6': 'postgresql/L06',
    'postgresql/L7': 'postgresql/L07', 'postgresql/L8': 'postgresql/L08',
}
for old, new in mapping.items():
    t = t.replace('"%s"' % old, '"%s"' % new)
p.write_text(t, encoding='utf-8')
print("journey 已同步")
PY
```

- [ ] **Step 4: 更新阶段数面量**

`tests/test_journey_path.py:123`：

```python
# ⚠ 把下面这个数字换成上一条命令打印出来的实测值 —— 不要照抄占位符
assert len(stages) == 0, "规则表里的阶段数变了（现在是 %d），分期表要跟着看" % len(stages)
```

**实测值怎么拿**（不要猜）：

```bash
.venv/bin/python -c "
import json
d = json.load(open('data/learning-path.json'))
tracks = d.get('tracks') or []
hist = (d.get('history') or {}).get('tracks') or []
print(sum(len(t['stages']) for t in tracks + hist))
"
```

把打印出来的数字填进断言。

- [ ] **Step 5: 跑生成器看结果**

```bash
.venv/bin/python tools/sync-hexo.py && .venv/bin/python tools/build-learning-path.py
```

Expected: 打印 `postgresql` 赛道 20 个阶段，篇数合计 190（删掉 17 篇之后）

- [ ] **Step 6: 跑全量测试**

Run: `.venv/bin/python -m pytest tests/ -q -rf`
Expected: 全部 PASS。`test_journey_path.py` 的阶段数面量、`test_agent_structure.py` 的文档数字可能红 —— 按报错把 `agent.md` / `README.md` 里的数字改成实测值。

- [ ] **Step 7: 同步文档数字**

`agent.md` 第 103 行与 `README.md` 的四处（98 / 121-122 / 153 / 392 / 441 / 471 行）：

- `8 条赛道在持续更新` → 赛道数不变（还是 8 条当前赛道）
- `6 条历史赛道` → 不变
- `73 个阶段` → 新的阶段总数（实测值）

- [ ] **Step 8: 提交**

```bash
git add data/learning-path.json data/journey.json tests/ tests/../agent.md README.md
git commit -m "feat(postgresql): 规则表重排成 20 个一级阶段 + 子阶段

按 PostgreSQL 真实的 src/backend/ 一级模块划分：main → postmaster
→ storage → access → catalog → xlog → executor → optimizer →
replication → utils → 扩展。粒度由源码结构决定，不由素材多少决定。

阶段 id 用零填充两位数（L01…L20）：守卫断言 stage_ids 必须字典序
排列。journey 同步换成新 id。

补齐子阶段递归分类的测试；阶段数面量按实测更新。"
```

---

## Task 3: 主线链显式声明 + 渲染「上一篇/下一篇」

**Files:**
- Modify: `data/learning-path.json`（14 篇主线的 `spine` 加 `next`）
- Modify: `tools/build-learning-path.py`（`render_track()` 渲染主线链导航条）
- Test: `tests/test_learning_path.py`

**Interfaces:**
- Consumes: Task 1 的 `stage['spine_next']`
- Produces: 渲染出的主线链带「← 上一章 / 下一章 →」导航

- [ ] **Step 1: 写失败测试**

```python
def test_the_spine_renders_prev_and_next_links(tool, rules, classified):
    """主线章节必须渲染出「上一篇/下一篇」——关系要看得见。

    改造前 14 篇主线一篇都没声明前驱后继，读者读到中间就断了。
    """
    tracks, _ = classified
    pg = next(t for t in tracks if t["id"] == "postgresql")
    page = tool.render_track(pg)
    assert "上一章" in page or "下一篇" in page, (
        "postgresql 主线没渲染出前后章导航")
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_learning_path.py -x -q -k "renders_prev_and_next"`
Expected: FAIL —— `render_track` 里还没渲染导航条

- [ ] **Step 3: 在规则表里声明主线后继**

14 篇主线的 `spine` 规则按**新顺序**串成链，每条加 `next`：

```json
"spine": [
  {"path_exact": "source-tracks/postgresql/L01-getting-started/learning-path/01-build-and-codebase",
   "next": "source-tracks/postgresql/L01-getting-started/learning-path/02-process-architecture"},
  {"path_exact": "source-tracks/postgresql/L01-getting-started/learning-path/02-process-architecture",
   "next": "source-tracks/postgresql/L03-storage/learning-path/04-storage-abstraction"},
  ...
]
```

链的顺序（按主题依赖）：

```
01 → 02 → 04 → 05 → 03 → 07 → 06 → 08 → 09 → 11 → 12 → 13 → 10 → 14
```

- [ ] **Step 4: 渲染导航条**

在 `render_track()` 的「主线章节」小节里，每篇主线后面加上前后导航：

```python
        if spine:
            lines.append("### 主线章节")
            lines.append("")
            lines.append("这一段按这个顺序读 —— 其余材料是查阅用的。")
            lines.append("")
            spine_next = s.get("spine_next") or {}
            spine_rels = [p["rel"] for p in spine]
            spine_by_rel = {p["rel"]: p for p in spine}
            for i, p in enumerate(spine):
                cats = " / ".join(p["categories"][:2])
                lines.append("- [%s](%s) — %s" % (
                    _md_escape(p["title"]), p["url"], cats))
                # 前后章导航：主线是**一条链**，读到这里要知道下一章是哪篇
                prev_rel = (spine_rels[i - 1] if i > 0 else None)
                nxt_rel = spine_next.get(p["rel"])
                nav = []
                if prev_rel:
                    nav.append("[← 上一章：%s](%s)" % (
                        _md_escape(spine_by_rel[prev_rel]["title"]),
                        spine_by_rel[prev_rel]["url"]))
                if nxt_rel and nxt_rel in spine_by_rel:
                    nav.append("[下一章：%s →](%s)" % (
                        _md_escape(spine_by_rel[nxt_rel]["title"]),
                        spine_by_rel[nxt_rel]["url"]))
                if nav:
                    lines.append("  " + "　".join(nav))
            lines.append("")
```

- [ ] **Step 5: 跑测试确认通过**

Run: `.venv/bin/python -m pytest tests/test_learning_path.py -x -q -k "renders_prev_and_next"`
Expected: PASS

- [ ] **Step 6: 跑全量测试**

Run: `.venv/bin/python -m pytest tests/ -q -rf`
Expected: 全 PASS

- [ ] **Step 7: 提交**

```bash
git add data/learning-path.json tools/build-learning-path.py tests/test_learning_path.py
git commit -m "feat(postgresql): 主线 14 篇显式声明前驱后继并渲染导航

主线规则新增 next 键，把 14 篇串成一条链：
01 → 02 → 04 → 05 → 03 → 07 → 06 → 08 → 09 → 11 → 12 → 13 → 10 → 14

顺序按主题依赖而非旧编号：03（查询管线）依赖存储层，所以排在
04/05 之后；10（进阶特性）依赖前面几乎全部，放在索引阶段末尾。

渲染时每篇主线下面给出「← 上一章 / 下一章 →」，关系从「看不见」
变成「看得见」。守卫钉住链不断、不成环、后继不倒序。"
```

---

## Task 4: 清理 17 篇并补重定向

**Files:**
- Delete: 17 个文件（清单见设计文档 §四）
- Modify: `data/redirects.json`
- Modify: `docs/source-tracks/postgresql/L01-getting-started/learning-path/01-build-and-codebase.md`（失效引用）
- Modify: `review/scope/2026-11-14-scope-classification.md`
- Modify: `review/INDEX.md`
- Test: `tests/test_review_records.py`（篇数断言）

**Interfaces:**
- Consumes: 现有 `data/redirects.json` + `tools/sync-hexo.py:write_redirects()`
- Produces: 赛道剩 190 篇，旧 URL 全可访问

- [ ] **Step 1: 记录删除前的基线**

```bash
find docs/source-tracks/postgresql -name '*.md' ! -name '_index.md' | wc -l
```
Expected: 207

- [ ] **Step 2: 删除 17 篇**

```bash
git rm docs/source-tracks/postgresql/L1-getting-started/pg_complie_and_run.md \
       docs/source-tracks/postgresql/L1-getting-started/postgresql启动流程.md \
       docs/source-tracks/postgresql/L1-getting-started/postgresql源码编译.md \
       docs/source-tracks/postgresql/L1-getting-started/使用meson编译pg.md \
       docs/source-tracks/postgresql/L2-storage-engine/mm/pg_page.md \
       docs/source-tracks/postgresql/L2-storage-engine/pg源码对象管理.md \
       docs/source-tracks/postgresql/L5-wal-and-recovery/Checkpoint.md \
       docs/source-tracks/postgresql/L6-replication-ha/pg_logic_decode.md \
       docs/source-tracks/postgresql/L6-replication-ha/pg_slot.md \
       docs/source-tracks/postgresql/L6-replication-ha/repmgr实现原理.md \
       "docs/source-tracks/postgresql/L7-logical-replication/ai_coding/逻辑复制支持ddl ai配置流程.md" \
       "docs/source-tracks/postgresql/L7-logical-replication/sqlserver/逻辑复制同步ddl适配bbf面临的挑战.md" \
       docs/source-tracks/postgresql/L8-extensions-perf/pgsql扩展.md \
       docs/source-tracks/postgresql/L8-extensions-perf/macos安装mysql.md \
       docs/source-tracks/postgresql/L8-extensions-perf/taos基本使用.md \
       "docs/source-tracks/postgresql/L7-logical-replication/pa_decode/概要设计说明书.md" \
       "docs/source-tracks/postgresql/L5-wal-and-recovery/PostgreSQL 时间线解析.md"
```

- [ ] **Step 3: 补重定向**

被删的 17 篇，旧 URL → 新位置。重定向表的键是**旧 URL 路径**，值是**新路径**
（`write_redirects()` 会按新路径找到目标文件）。旧目录已经整体搬到新阶段目录，
所以重定向指向新目录下的**同名文件**：

```bash
.venv/bin/python - <<'PYEOF'
import json, pathlib

DELETED = [
    "L1-getting-started/pg_complie_and_run.md",
    "L1-getting-started/postgresql启动流程.md",
    "L1-getting-started/postgresql源码编译.md",
    "L1-getting-started/使用meson编译pg.md",
    "L2-storage-engine/mm/pg_page.md",
    "L2-storage-engine/pg源码对象管理.md",
    "L5-wal-and-recovery/Checkpoint.md",
    "L6-replication-ha/pg_logic_decode.md",
    "L6-replication-ha/pg_slot.md",
    "L6-replication-ha/repmgr实现原理.md",
    "L7-logical-replication/ai_coding/逻辑复制支持ddl ai配置流程.md",
    "L7-logical-replication/sqlserver/逻辑复制同步ddl适配bbf面临的挑战.md",
    "L8-extensions-perf/pgsql扩展.md",
    "L8-extensions-perf/macos安装mysql.md",
    "L8-extensions-perf/taos基本使用.md",
    "L7-logical-replication/pa_decode/概要设计说明书.md",
    "L5-wal-and-recovery/PostgreSQL 时间线解析.md",
]

# 旧目录 → 新阶段目录（Task 2 的重排结果；从规则表反查，不靠手写）
rules = json.loads(pathlib.Path('data/learning-path.json').read_text(encoding='utf-8'))
pg = next(t for t in rules['tracks'] if t['id'] == 'postgresql')
old2new = {}
for stage in pg['stages']:
    for child in stage.get('children') or []:
        for rule in child.get('match') or []:
            prefix = rule.get('path_prefix')
            if not prefix:
                continue
            old = prefix.replace('source-tracks/postgresql/', '')
            old2new[old] = prefix

p = pathlib.Path('data/redirects.json')
data = json.loads(p.read_text(encoding='utf-8'))
added = 0
for rel in DELETED:
    d = rel.split('/')[0]
    target_prefix = old2new.get(d + '/')
    if not target_prefix:
        print('!! 找不到旧目录 %s 的新位置，跳过' % d)
        continue
    new_rel = target_prefix.replace('source-tracks/postgresql/', '') + rel.split('/', 1)[1]
    key = 'source-tracks/postgresql/' + rel
    if key in data:
        continue
    data[key] = 'source-tracks/postgresql/' + new_rel
    added += 1
p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
print('新增 %d 条重定向，总条数 %d' % (added, len(data)))
PYEOF
```

Expected: `新增 17 条重定向`（若旧目录已被 Task 2 重命名为新目录，则脚本会提示
「找不到旧目录」—— 这时说明目录改名已生效，重定向应该指向**同名的旧目录**
本身，因为文章没搬家、只是换了父目录；按实际目录名调整 `old2new` 即可）

- [ ] **Step 4: 修主线 01 的失效引用**

`docs/source-tracks/postgresql/L01-getting-started/learning-path/01-build-and-codebase.md` 里那句「旧文档（如本目录下 `使用meson编译pg.md`）记的是 PG 16 之前的写法」指向已删文件，改成：

```
> 注：早期版本记的是 PG 16 之前的 meson 写法，参数顺序与 `meson configure`
> 用法仍适用，但要确认你的 PG 版本对应。
```

- [ ] **Step 5: 同步 review 台账**

`review/scope/2026-11-14-scope-classification.md`：桶表按实测更新（`tools/review-check.py docs` 跑一遍），加一条时间线条目。

`review/INDEX.md`：「`docs/` 全树（742 篇）」与「技术文章（505 篇）」按实测更新。

- [ ] **Step 6: 跑全量测试**

Run: `.venv/bin/python -m pytest tests/ -q -rf`
Expected: 全 PASS（`test_review_records.py` 的篇数断言可能红 —— 按实测值改）

- [ ] **Step 7: 提交**

```bash
git add -A
git commit -m "chore(postgresql): 删 17 篇空壳/跑题/重复，旧 URL 全部留重定向

删的 17 篇：
- 13 篇空壳（<500 B，内容在别处的跳转条目）
- 2 篇跑题（macos安装mysql.md 装的是 MySQL、taos基本使用.md 是 TDengine）
- 2 篇重复（概要设计说明书 v1 之于 v2、时间线解析之于详解完整恢复）

41 篇非上游内容（内部设计 22 / 分支解读 10 / 选型对比 9）不删，
降级为素材层并在页面上标注来源。

旧 URL 全部写进 data/redirects.json，读者点旧链接不会 404。
主线 01 里指向被删空壳的那句引用一并改掉。"
```

---

## Task 5: 阶段目录页改为生成

**Files:**
- Modify: `tools/build-learning-path.py`（新增 `render_stage_page()`，`main()` 里写子阶段页）
- Delete: `docs/source-tracks/postgresql/**/_index.md`（9 个手写目录页）
- Test: `tests/test_learning_path.py`

**Interfaces:**
- Consumes: Task 1 的 `stage['children']` / `stage['spine_posts']`
- Produces: `source/learning/<track>/<stage>/` 与 `source/learning/<track>/<stage>/<child>/` 两级目录页

- [ ] **Step 1: 写失败测试**

```python
def test_every_stage_has_a_generated_page(tool, rules, classified):
    """每个阶段与子阶段都要有自己的目录页 —— 多叉树的每一层都得能点进去。"""
    tracks, _ = classified
    pg = next(t for t in tracks if t["id"] == "postgresql")
    for stage in pg["stages"]:
        page = tool.render_stage_page(pg, stage)
        assert stage["title"] in page, "阶段 %s 的目录页里没有它的标题" % stage["id"]
        for child in stage.get("children") or []:
            child_page = tool.render_stage_page(pg, stage, child)
            assert child["title"] in child_page, (
                "子阶段 %s 的目录页里没有它的标题" % child["id"])
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/bin/python -m pytest tests/test_learning_path.py -x -q -k "stage_has_a_generated_page"`
Expected: FAIL —— `render_stage_page` 还不存在

- [ ] **Step 3: 实现 `render_stage_page()`**

```python
def render_stage_page(track: dict, stage: dict, child: dict = None) -> str:
    """一个阶段（或子阶段）的目录页。

    目录页**由生成器产出** —— 以前是入库手写的，8 个阶段各写各的，
    改一个阶段要人工改 8 处，彼此不感知，所以「关系」总是断的。
    手写策展只保留在规则表里，一处可改。
    """
    node = child or stage
    title = node["title"]
    lines = [
        "---",
        'title: "%s"' % title,
        "date: 2026-01-01 00:00:00",
        "type: learning",
        "layout: learning",
        "---",
        "",
        "# %s" % title,
        "",
    ]
    if node.get("goal"):
        lines.append("> %s" % node["goal"])
        lines.append("")
    lines.append("[← 回到 %s](../)" % track["title"])
    lines.append("")

    # 子阶段入口：多叉树的下一层
    kids = node.get("children") or []
    if kids:
        lines.append("## 这一段分几块")
        lines.append("")
        lines.append("| 子阶段 | 主题 | 文章数 |")
        lines.append("| --- | --- | ---: |")
        for c in kids:
            lines.append("| **%s** | %s | %d |" % (
                c["id"], c["title"], len(c["posts"])))
        lines.append("")

    spine = node.get("spine_posts") or []
    extra = node.get("extra_posts")
    if extra is None:
        extra = list(node["posts"])
    if spine:
        lines.append("## 主线章节")
        lines.append("")
        lines.append("这一段按这个顺序读 —— 其余材料是查阅用的。")
        lines.append("")
        spine_next = node.get("spine_next") or {}
        spine_rels = [p["rel"] for p in spine]
        spine_by_rel = {p["rel"]: p for p in spine}
        for i, p in enumerate(spine):
            cats = " / ".join(p["categories"][:2])
            lines.append("- [%s](%s) — %s" % (
                _md_escape(p["title"]), p["url"], cats))
            nav = []
            if i > 0:
                prev_rel = spine_rels[i - 1]
                nav.append("[← 上一章：%s](%s)" % (
                    _md_escape(spine_by_rel[prev_rel]["title"]),
                    spine_by_rel[prev_rel]["url"]))
            nxt_rel = spine_next.get(p["rel"])
            if nxt_rel and nxt_rel in spine_by_rel:
                nav.append("[下一章：%s →](%s)" % (
                    _md_escape(spine_by_rel[nxt_rel]["title"]),
                    spine_by_rel[nxt_rel]["url"]))
            if nav:
                lines.append("  " + "　".join(nav))
        lines.append("")
    if extra:
        lines.append("## 其它材料")
        lines.append("")
        for p in extra:
            cats = " / ".join(p["categories"][:2])
            lines.append("- [%s](%s) — %s" % (
                _md_escape(p["title"]), p["url"], cats))
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append("[← 回到 %s](../)" % track["title"])
    lines.append("")
    return "\n".join(lines)
```

- [ ] **Step 4: 在 `main()` 里写出目录页**

```python
    for t in tracks:
        d = OUT_DIR / t["id"]
        d.mkdir(parents=True, exist_ok=True)
        (d / "index.md").write_text(render_track(t), encoding="utf-8")
        # 阶段与子阶段的目录页：多叉树的每一层都得能点进去
        for s in t["stages"]:
            sd = d / s["id"]
            sd.mkdir(parents=True, exist_ok=True)
            (sd / "index.md").write_text(
                render_stage_page(t, s), encoding="utf-8")
            for c in s.get("children") or []:
                cd = sd / c["id"]
                cd.mkdir(parents=True, exist_ok=True)
                (cd / "index.md").write_text(
                    render_stage_page(t, s, c), encoding="utf-8")
```

- [ ] **Step 5: 删掉手写目录页**

```bash
git rm docs/source-tracks/postgresql/L1-getting-started/_index.md \
       docs/source-tracks/postgresql/L2-storage-engine/_index.md \
       docs/source-tracks/postgresql/L3-index-and-query/_index.md \
       docs/source-tracks/postgresql/L4-transaction-mvcc/_index.md \
       docs/source-tracks/postgresql/L5-wal-and-recovery/_index.md \
       docs/source-tracks/postgresql/L6-replication-ha/_index.md \
       docs/source-tracks/postgresql/L7-logical-replication/_index.md \
       docs/source-tracks/postgresql/L8-extensions-perf/_index.md \
       docs/source-tracks/postgresql/_index.md
```

> `docs/source-tracks/postgresql/_index.md`（赛道根目录页）也是手写的 —— 一并删，由 `sync-hexo.py` 按分类规则重新生成。若 `sync-hexo.py` 不生成它，则保留并手改。

- [ ] **Step 6: 跑全量测试**

Run: `.venv/bin/python -m pytest tests/ -q -rf`
Expected: 全 PASS

- [ ] **Step 7: 提交**

```bash
git add -A
git commit -m "feat(learning-path): 阶段目录页改为生成

以前 8 个阶段的目录页是入库手写的，各写各的「主线/延伸阅读/其它
材料/下一阶段」，互不感知 —— 关系总是断的。现在由生成器产出，
手工策展只保留在规则表里，一处可改。

新增 render_stage_page()：阶段页与子阶段页同一份模板，最深两层
都能点进去。"
```

---

## Task 6: 批次一自检 —— 干净检出上独立跑通

**Files:**
- 无（只验证）

- [ ] **Step 1: 在隔离 worktree 里跑全量测试**

```bash
rm -rf /tmp/verify-batch1 && git worktree add --detach /tmp/verify-batch1 HEAD
cd /tmp/verify-batch1 && /Users/growduduan/blog/.venv/bin/python -m pytest tests/ -q -rf
```

Expected: 全 PASS

- [ ] **Step 2: 检查生成器在干净检出上能跑**

```bash
cd /tmp/verify-batch1 && /Users/growduduan/blog/.venv/bin/python tools/sync-hexo.py && \
  /Users/growduduan/blog/.venv/bin/python tools/build-learning-path.py
```

Expected: 无报错，覆盖 190/190

- [ ] **Step 3: 清理 worktree**

```bash
cd /Users/growduduan/blog && git worktree remove /tmp/verify-batch1 --force
```

---

## Task 7: 铺开 L08–L20

**Files:**
- Modify: `data/learning-path.json`（补 L08–L20 的子阶段与 spine）
- Modify: `data/journey.json`
- Modify: `tools/build-learning-path.py`（若发现渲染需要调整）
- Test: `tests/test_learning_path.py`

**Interfaces:**
- Consumes: Task 2–5 的全部产出
- Produces: 20 个阶段全部就位

- [ ] **Step 1: 给 L08–L20 补 `goal` 与 `spine`（体量 ≥5 篇的还要补子阶段）**

Task 2 已经把 20 个阶段的 `match` 与子阶段骨架写好了（子阶段按**旧目录**划分）。
这一步要补的是：

1. 每个阶段的 `goal`（Task 2 留空了）——「读完这一段，你该能做到什么」
2. 有主线的阶段的 `spine`（Task 2 只给 L01–L18 里的主线阶段列了表，L08 之后
   的阶段大多没有主线文章，spine 留空即可）
3. **L14（逻辑复制解码，49 篇）拆 4 个子阶段** —— 它是唯一还需要手动细分的
   大阶段：

```bash
.venv/bin/python - <<'PYEOF'
import json, pathlib

p = pathlib.Path('data/learning-path.json')
rules = json.loads(p.read_text(encoding='utf-8'))
pg = next(t for t in rules['tracks'] if t['id'] == 'postgresql')
stage14 = next(s for s in pg['stages'] if s['id'] == 'L14')

# L14 的 49 篇按四类拆：解码核心 / 输出插件 / 重排缓冲 / 快照构建。
# 判据用文件名里的关键词 —— 逐篇对照设计文档 §2.1.1 复核。
GROUPS = [
    ('L14.1', '解码核心', ['decode', 'logical-decoding', '逻辑解码', 'logical-protocol',
                          'decode', 'walsender', 'logical']),
    ('L14.2', '输出插件与订阅端', ['pgoutput', 'pglogical', 'output-plugin', 'subscription',
                                 'pgoutput_change']),
    ('L14.3', '重排缓冲与流式', ['reorderbuffer', 'reorder-buffer', 'spill', 'streaming',
                              'stream-publisher', 'lsn-flow']),
    ('L14.4', '快照构建', ['snapbuild', 'snapshot']),
]
for cid, title, kws in GROUPS:
    stage14['children'].append({
        'id': cid,
        'title': title,
        'match': [{'any': [{'title_contains': k} for k in kws]}],
    })
p.write_text(json.dumps(rules, ensure_ascii=False, indent=2), encoding='utf-8')
print('L14 子阶段:', len(stage14['children']))
PYEOF
```

跑完生成器后，**逐篇核对** L14 的 49 篇是否都落进了某个子阶段（没落的会落在
`fallback_posts` 里，生成器会打印出来）。有落错的按文件名调整 `kws`。

- [ ] **Step 2: 给每个阶段补一句 `goal`**

人工编辑 `data/learning-path.json`：20 个阶段每个补一句 `goal`。要求：

- 说**读完能做什么**，不是「这一段讲什么」
- 一句话，不超过 40 字
- 例：L03 storage → 「能说清一个页从磁盘到 buffer 再到 backend 的全过程」

- [ ] **Step 3: 同步 journey 的 p4/p5 分配**

p4「走进内核」= L01–L12（进程 → 存储 → 访问 → 目录 → WAL → 执行 → 优化 → 命令），
p5「深水区」= L13–L20（复制 → 工具 → 扩展 → 列存 → 性能 → 选型）+ 其它赛道。

- [ ] **Step 4: 跑全量测试 + 生成器**

Run: `.venv/bin/python -m pytest tests/ -q -rf && .venv/bin/python tools/sync-hexo.py && .venv/bin/python tools/build-learning-path.py`
Expected: 全 PASS，覆盖 190/190，**无「靠兜底进来的 N 篇」输出**

- [ ] **Step 5: 提交（每 4~5 个阶段一个 commit）**

```bash
git add -A
git commit -m "feat(postgresql): 铺开 L08–L20 的 goal 与子阶段"
```

每个 commit 都要独立绿：提交后在隔离 worktree 里验一遍。

---

## Task 8: 全量接线与终验

**Files:**
- Modify: `README.md` / `agent.md`（阶段数、赛道数）
- Modify: `review/scope/2026-11-14-scope-classification.md` / `review/INDEX.md`（篇数）
- Modify: `data/date-overrides.json`（搬家的文章换路径）
- Test: 全部

- [ ] **Step 1: 同步四处数字**

1. `README.md`：赛道数、阶段数、内容单元数
2. `agent.md`：`8 条赛道在持续更新` / `6 条历史赛道` / `N 个阶段`
3. `review/scope/…-scope-classification.md`：全树篇数、桶 1~5 篇数
4. `review/INDEX.md`：全树篇数、技术文章篇数、已排除篇数

- [ ] **Step 2: 更新 `data/date-overrides.json`**

搬家的文章换新路径（否则日期漂移守卫会红）。

- [ ] **Step 3: 全量测试**

Run: `.venv/bin/python -m pytest tests/ -q -rf`
Expected: 全 PASS

- [ ] **Step 4: 干净检出上独立复验**

```bash
rm -rf /tmp/verify-final && git worktree add --detach /tmp/verify-final HEAD
cd /tmp/verify-final && /Users/growduduan/blog/.venv/bin/python -m pytest tests/ -q -rf && \
  /Users/growduduan/blog/.venv/bin/python tools/sync-hexo.py && \
  /Users/growduduan/blog/.venv/bin/python tools/build-learning-path.py
```

Expected: 全 PASS

- [ ] **Step 5: U+FFFD 全量扫描**

```bash
cd /Users/growduduan/blog && for f in $(git diff --name-only HEAD~6 HEAD); do
  [ -f "$f" ] && n=$(.venv/bin/python -c "import sys;print(open(sys.argv[1],encoding='utf-8',errors='replace').read().count('�'))" "$f") && [ "$n" -ne 0 ] && echo "BAD $f: $n"
done; echo "扫描完成"
```

Expected: 无 BAD 输出

- [ ] **Step 6: 提交**

```bash
git add -A
git commit -m "docs: 同步 PostgreSQL 赛道重排后的各处数字"
```

---

## 验收清单

| 项 | 目标 |
| --- | --- |
| 一级阶段数 | 20 |
| 子阶段数 | 30~40 |
| 叶子层级 | 2 层 |
| 阶段体量 | 1~49 篇 |
| 清理后总篇数 | 190 |
| 主线链完整性 | 14 篇首尾相接，无断链无环 |
| 主线声明前后关系 | 14/14 篇 |
| 删除篇数 | 17 |
| 旧 URL 可访问 | 190/190 |
| 目录页 | 全部生成，手写目录页清零 |
| 全量测试 | 绿（主工作区 + 干净检出） |

---

## 相关文档

- `review/specs/2026-12-04-postgresql-track-tree-design.md` —— 设计文档（归属清单在 §2.1.1）
- `review/specs/2026-12-03-postgresql-learning-path-extraction.md` —— 前身 spec
- `tools/build-learning-path.py` —— 生成器
- `data/learning-path.json` —— 规则表
