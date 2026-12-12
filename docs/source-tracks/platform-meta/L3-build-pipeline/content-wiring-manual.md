---
description: "往已有阶段加一篇、赛道里加一个阶段、开一条新赛道——各自要接哪几根线、按什么顺序、哪些坑踩过一次就够：一份照着走的接线手册。"
tldr: "加文章七步、加阶段八处、开赛道再加四件；两条铁律：日期先提交再固化，台账永远整表重算。"
difficulty: 2
---

# 加一篇文章、开一条赛道：接线手册

| 编写人 | 编写时间 | 适用版本 |
| --- | --- | --- |
| growdu | 2026-12-08（2026-12-12 增补知识元数据树与播客统计两处暗账） | 13 条当前赛道 + 6 条历史 · 130 个阶段 · 知识元数据树已上线 · agent.md §5 配方的展开 |

想在站上多一篇文章，看起来是「写一个 md 文件」的事；
实际要动的是正文之外的一串接线——日期要固化、台账要重算、
两份规格里的常量可能要挪一格。
`agent.md` §5 里已经有配方（那是给 AI 模型的操作契约）；
这篇把同一套配方摊开成**人照着走的分步手册**，
重点补两样配方里说不透的东西：**顺序**（哪步必须在哪步之后）和
**暗账**（哪些数字看起来没人管、其实有测试盯着）。

顺序不是风格偏好。日期固化跑早了，文章会被永久钉在 2024-01-01；
台账篇数手改了，测试当场打回。这两个坑都真实发生过。

---

## 一、先把词对齐：你说的「系列」，仓库里叫赛道

站上的内容结构有两层，日常说话和仓库术语不是同一套词：

| 你的说法 | 仓库术语 | 住在哪 | 例子 |
| --- | --- | --- | --- |
| 系列 | 赛道（track） | `data/learning-path.json` 的 `tracks` | `linux-kernel`、`vllm` |
| 系列里的分册 | 阶段（stage） | 同一份文件的 `stages` 数组 | `L10-memory-reclaim` |
| 一篇文章 | 内容单元 | `docs/source-tracks/<赛道>/<阶段>/<文件>.md` | 这篇本身 |

所以「新加一个系列」在仓库里是两个不同的问题，先想清楚要哪个：

- 只是想让**现有赛道**多放一批同主题的文章 → 在赛道里**新增一个阶段**（场景二）；
- 想开一条**全新的学科线**，现有赛道没有它的位置 → **新增一条赛道**（场景三）；
- 赛道和阶段都够用，只是**多写一篇** → 场景一，也是最常见的。

判断不了的时候有个笨办法：翻 `data/learning-path.json` 里赛道列表，
看有没有哪条的 `title` 跟你想写的东西是一个学科。有，就往里加；
没有，才值得开新赛道。

---

## 二、接线全景：一篇文章落站上，牵动哪些文件

场景一只需要动其中四个；场景二、三逐级往上加。

| 文件 | 角色 | 场景一 | 场景二 | 场景三 |
| --- | --- | --- | --- | --- |
| `docs/source-tracks/<赛道>/<阶段>/<文件>.md` | 正文（唯一要「写」的东西） | ✍️ 写 | ✍️ 写（起步文） | ✍️ 写（起步文） |
| 同目录的 `_index.md` | 阶段目录页，登记文章 | ✍️ 加一行 | ✍️ 新建 | ✍️ 新建 |
| `data/learning-path.json` | 赛道与阶段的规则表 | 不动 | ✍️ 加阶段 | ✍️ 加赛道 + 阶段 |
| `data/journey.json` | 成长路线分期 | 不动 | ✍️ 归期 | ✍️ 归期 |
| `data/date-overrides.json` | 首次提交日期固化 | ✍️ 重算 | ✍️ 重算 | ✍️ 重算 |
| `data/knowledge/content/documents/<合集>.json` | 知识元数据登记（系列页与面包屑的数据源） | ✍️ 登记 | ✍️ 登记 | ✍️ 登记 |
| `aiv/人格规范.md` + `docs/` 下的发布副本 | 能力地图的赛道篇数 | ✍️ 两份一起改 | ✍️ 两份一起改 | ✍️ 两份一起改 |
| `review/scope/` 台账 + `review/INDEX.md` | 审校范围与篇数 | ✍️ 重算 | ✍️ 重算 | ✍️ 重算 |
| `tests/test_podcast_spec.py` + `publish/spec/08`、`09` | EV-06 的 p90 常量与六期母稿统计 | ✍️ 视语料重算 | 同左 | 同左 |
| `themes/matery/source/css/tech.css` | 赛道配色 | 不动 | 不动 | ✍️ 加两条 |
| `agent.md`、`README.md`、`tests/test_journey_path.py` | 阶段数字面量 | 不动 | ✍️ 三处一起改 | ✍️ 三处一起改 |

两条口径先钉住，后面每一步都建立在它们上面：

- **改的永远是入库的事实**：`docs/`、`data/`、`review/`、主题源码。
  `source/`、`public/` 是构建产物，别碰、别提交、别拿它们当依据。
- **规则表的地址就是目录**：阶段的 `match` 用 `path_prefix` 指向
  `docs/source-tracks/<赛道>/<阶段目录>/`。文件落进这个目录，归属自动对上
  ——这就是场景一「一行规则都不用改」的原因，也是落位不能随意的理由。

---

## 三、场景一：往已有阶段加一篇文章（七步）

按顺序走。第 5 步之前都可以随便重来，第 6 步开始有顺序约束。

### 第 1 步：落位

`docs/source-tracks/<赛道>/<阶段目录>/<文件名>.md`。
阶段目录名照抄规则表里该阶段的 `dir`——目录就是地址。
文件形态照邻居：无图的文章用单个 `<slug>.md`；
带图的文章用 `<slug>/index.md`（page bundle），图放同目录。
别用 `_index.md`——那是阶段目录页，不是文章。

### 第 2 步：front matter 和正文骨架

front matter 只有一个必写字段：`description`（≤ 150 字）。
`tldr`（≤ 120）、`difficulty` 可选。
**只有要进发布候选集的文章**才写 `platforms` 列表——
不写就不进任何平台，这是内容契约的规定，不是调度器的默认行为。
`platforms` 底下必须是列表项（`- wechat`），写成缩进标量会**静默**不进候选集。

正文形状照同赛道邻居：H1 标题 → 编写人表 → 正文。
正文按六段骨架写，审校时「主旨明确」「引出下一篇」两条就不用返工：

| 段 | 写什么 |
| --- | --- |
| 钩子 | 一个具体场景，或一个反直觉的结论——读者第一眼知道这篇跟他有关 |
| 一句话主旨 | 这篇替读者解决什么难题 |
| 读者起点 | 本文假设你已经知道什么、还不知道什么 |
| 展开 | 每节一个具体例子；术语先解释后使用 |
| 取舍 | 为什么这么做、别的方案为什么没选 |
| 结尾 | 可带走的产物 + 把读者送到下一篇 |

「送到下一篇」照**同一阶段目录页的「本系列文章」清单**：
清单里链接出现的先后就是读者该读的先后，结尾给链接或给一句
「理解了这条链，下一篇看 X 就顺下来了」。两样都没有，读者读完就走了。

### 第 3 步：登记两处——阶段目录页 + 知识元数据树

打开同目录的 `_index.md`，在「本系列文章」清单里加一条
（标题链接 + 一句它讲什么）。这不是可选项——
上一节的「送到下一篇」和读者按目录页找文章，靠的都是这张清单。

再到 `data/knowledge/content/documents/<合集>.json` 登记一条：
`source` 指到正文文件，`permalink` 与站上一致，`summary` 是读者在
系列页看到的摘要，`stage_id` 指回所属系列（合集=赛道、系列=阶段、
文档=文章，2026-12-11 起的第三级导航——系列独立页与文章页面包屑——
数据源就是这棵树）。新增阶段/子阶段还要动 `content/series/<合集>.json`
的 `stages`。登记完跑：

```bash
python3 tools/build-knowledge.py validate
```

**「语料全覆盖」是硬性错误**：每篇已归类文章都必须有登记，
每条登记都要对应真实文章，少一条测试当场红；
摘要缺失只是警告——那是编辑待办，不是结构损坏。

### 第 4 步：本地过一遍闸门

```bash
npm run sync                                        # docs/ 或 data/ 动了就要跑
python3 tools/check-content-contract.py            # 内容契约：违规退出码 1
python3 tools/build-knowledge.py validate          # 知识元数据：语料全覆盖、引用可解析
python3 tools/check-internal-links.py --docs-only  # 母稿侧站内断链
python3 tools/build-journey.py --check             # 篇数自洽、站内链接
python3 -m pytest tests/ -q                         # 根级站点契约测试
python3 tools/review-check.py docs/source-tracks/<赛道>/<阶段>/<你的文章>.md
```

最后那条是**审校信号**不是闸门：给改稿排优先级用，
命中 `AIF-06`（加粗过密）或 `SEQ-01`（说了「下一篇」却没给链接）就顺手改掉。
系统 python 太老跑不动这些脚本时，用 `.venv/bin/python` 代替 `python3`。

到这一步为止全是可重来的：改错了改文件、重跑命令就行。

### 第 5 步：先显式 stage，再跑两个「暗账」重算

**先 `git add` 具体路径**（正文、目录页），然后跑两个重算脚本：

```bash
git add docs/source-tracks/<赛道>/<阶段>/xxx.md docs/source-tracks/<赛道>/<阶段>/_index.md
python3 tools/sync-review-scope.py     # 审校台账 + review/INDEX.md 的篇数
python3 tools/sync-docs-p90.py          # EV-06 的 p90 常量（tests + 两份 spec）
python3 tools/sync-podcast-spec-stats.py  # 六期播客母稿的字数/散文/压缩比（2026-12-12 增补）
```

为什么叫暗账：这几个数字看着没人管，其实都有测试盯着。
台账里每个篇数是从 `docs/` 实况**派生**的，
`tests/test_review_records.py` 按机械判据逐篇对账，手改必被打回。

p90 同理：它是语料字数分布的实测分位点，语料多一篇它就可能挪一格，
同一个常量写在 `tests/test_podcast_spec.py` 和两份 `publish/spec` 里，
手改漏一处就是一条红测试。**所以永远整表重算，永远不手改。**

第三个脚本只跟**六期播客母稿**有关（2026-12-12 rebase 合流时踩到）：
那六篇本身就是语料文章，正文一变——不限于加文章，引文重抄这种
语料修订也算——`publish/spec/08`、`09` 里手写的每期字数、散文与
压缩比就漂，规格钉着「规格数字 = 重算值」。另外母稿 front matter 的
`episode_sources` 源码清单**没有同步工具**：正文新增了源码引用，
清单要手补，少一条就是红。

p90 脚本只数 `git ls-files` 里**已入库**的文章——这就是第 5 步要先
`git add` 的原因：文件没进 index，脚本看不见它。
`git add` 永远列**具体路径**：多会话共用同一个工作区时，
`git add -A` 会把别的会话正写一半的东西一起带进这次提交。

### 第 6 步：提交

```bash
git commit -m "docs(<赛道>): <一句话说明>"
```

带上第 5 步产出的台账、常量刷新。一个 commit 必须在只有它自己的
干净检出上测试全绿——不放心就 `git worktree add` 到临时目录验一遍。
顺手把 `README.md`「当前状态」里的内容单元总数改准（它会随篇数漂移）。

### 第 7 步：固化日期——必须在提交之后

```bash
python3 tools/capture-dates.py --out data/date-overrides.json
git diff data/date-overrides.json   # 应该只有新文章那一行
git add data/date-overrides.json && git commit -m "chore(dates): 固化 <文章> 的首次提交日期"
```

为什么顺序不能反：文章的日期不是作者填的，是 `sync-hexo.py` 的
`git_date()` 从 git 历史里取的最早提交时间；**没有提交历史的路径，
它返回 2024-01-01**（`tools/sync-hexo.py:612` 的 fallback）。

`--out` 是全表重写——在提交之前跑，这个 fallback 就被写进表里**永久钉死**，
之后无论怎么重算都是 2024-01-01。这坑真实发生过。

`git diff` 那一步是安全网：正常只有新文章一行；
出现大片别的文章日期变了，停下来先弄清为什么再继续。

---

## 四、场景二：赛道里新增一个阶段（九处接线）

「少改一处就会漂移」指的就是这九处，一起改：

| # | 接线 | 要点 |
| --- | --- | --- |
| 1 | `data/learning-path.json` 加阶段 | `stages` 数组加 `{id, dir, title, goal, match}`。先想清楚在哪层：当前赛道放 `tracks`，历史赛道放 `history.tracks`（不出首页，但文章照样归类、页面照旧） |
| 2 | `docs/source-tracks/<赛道>/<新阶段>/_index.md` | 新建目录页：`title` / `description` / `cascade.categories` / `tags` |
| 3 | `data/knowledge/content/series/<赛道>.json` 加系列 | 新阶段进 `stages` 数组（`id` / `order` / `title` / `goal`）——文档登记的 `stage_id` 引用它，漏了这条系列页与面包屑就断了引用 |
| 4 | `data/journey.json` 归期 | 新阶段**恰好**归到一期；漏了它就从成长路线消失，守卫按「没归到任何一期」报 |
| 5 | `data/date-overrides.json` | 起步文章的日期，同场景一第 7 步（同样先提交） |
| 6 | 阶段数字面量三处 | `agent.md` §3.3、`README.md`、`tests/test_journey_path.py` 的 `assert len(stages) == 130`——一起改 |
| 7 | `review/scope/` 台账 | 新阶段目录页进桶 1；整表重算（场景一第 5 步） |
| 8 | 主题配色 | **只有新增赛道才要**（场景三）；阶段复用赛道配色，不用动 |
| 9 | 跑测试 | `python3 tools/build-journey.py --check` + `python3 tools/build-knowledge.py validate` + `python3 -m pytest tests/ -q` |

阶段编号三条规矩，都是为了让「已发布文章的 permalink 一个不变」：

- **末尾追加，不重编号**：往中间插编号会把后面所有阶段的路径全改掉；
- **要插在最前面，用 `L0`**：`llm-dev` 加「岗位地图」阶段就是这么干的，
  `L1–L8` 一动不动；
- **`L10` 起必须两位**（`L10`、`L11`……）：守卫按字典序验「阶段 id 递增」，
  `L9` 后面接 `L10` 一位写法会当场红。

起步文章本身照场景一全流程走一遍（落位、目录页、日期、台账、p90）。
另外规则表顶部的 `note` 字段是按日期追加的结构变更记录，
动结构时补一笔「什么时候、什么阶段、几篇」。

---

## 五、场景三：开一条新赛道（九处之上再加四件）

在场景二的九处之上，多四件：

**1. 落位次序。** `tracks` 数组的次序就是首页赛道卡片与 `/learning/`
总览页的渲染次序，插在哪就是动页面。默认插在 `nginx` 之后、
`ai-tools` 之前。排序有四条规矩：

- `llm-dev` 排最前（读者多半从大模型这条线进站）；
- `gpu-systems` 紧跟其后（它是 `llm-dev` 的地基）；
- 源码内核类聚前半段，同类线挨着读（`pgvector` 紧跟 `postgresql`、
  `spdk` 紧跟 `dpdk`）；
- `ai-tools` 与 `platform-meta` 永远压底。

**例外要写清理由**——
`spdk` 排在 `dpdk` 之后那次是第一条例外，理由写进了规则表的 note。

**2. `track_match` 与各阶段规则。** 赛道要写自己的 `track_match`（通常
`path_prefix` 指向 `source-tracks/<新赛道>/`），各阶段的 `match` 同场景二。
**`fallback_stage` 必须保持空**——守卫钉着「没有任何文章落在兜底阶段」，
有文章落进去说明它没有自己的规则，这就是接错了。

**3. 配色。** `themes/matery/source/css/tech.css` 加两条：
`.lane-card--<赛道 id>` 与 `.archive-card--<赛道 id>`。
注意改的是**主题源**那份，不是 `public/` 里的拷贝——拷贝下次构建就被冲掉。

**4. 列数不用管。** 首页卡片网格的列数是 `tools/build-learning-path.py`
的 `_column_count` 按卡片数现算的，加赛道它自己调，不出现
「最后一行只剩一张卡」的排法。

新赛道的阶段数、文章数进 `agent.md` / `README.md` 的字面量（场景二第 5 步），
台账与 p90 同样整表重算。**赛道主题想清楚再开**：新赛道意味着首页一张新卡片、
一条新配色、一串阶段与起步文——半途而废的赛道比不开更难看。

---

## 六、坑速查

| 坑 | 一眼看上去 | 实际是 |
| --- | --- | --- |
| 提交之前跑 `capture-dates.py --out` | 「先把日期记下来」 | 新文章没有提交历史，`git_date()` 回 2024-01-01，写进表里**永久钉死** |
| 手改台账里的篇数 | 「就多一篇，我改个数字」 | 篇数是派生值，`test_review_records` 按机械判据对账，必打回；跑 `sync-review-scope.py` |
| 手改 p90 常量 | 同上 | 同一个数写在测试 + 两份 spec 里；跑 `sync-docs-p90.py` |
| 改了六期播客母稿的正文 | 「就修几个引用」 | 字数一变，spec 08/09 的字数/压缩比跟着漂；跑 `sync-podcast-spec-stats.py`；正文新增源码引用后 `episode_sources` 要手补（没有同步工具） |
| 加了文章不登记知识元数据 | 「文件放对目录就行」 | 语料全覆盖是 `build-knowledge.py validate` 的硬性错误；系列页与面包屑的数据源就是它 |
| 能力地图只改一份 | 「人格规范就一份」 | 正本与 `docs/` 下的发布副本两份拷贝，只改一份红「发布副本一致性」那条 |
| `git add -A` | 图省事 | 多会话共用工作区，把别的会话写一半的东西一起提交；永远列具体路径 |
| `platforms:` 写成缩进标量 | 声明了平台 | 不是列表就不进候选集，且**静默**——没有任何报错 |
| 在 `docs/` 下建 `tests/`、`plans/`、`build/`、`frames/` 目录 | 放辅助文档 | 整棵目录被编译层**按目录名**静默排除，文章不会出现在站上 |
| 拿 `_index.md` 当文章写 | 文件也是 md | 它是阶段目录页，不是文章 |
| 改了 `docs/` 不跑 `npm run sync` | 「等等再跑」 | 页面停留在上一版，链接指向不存在的文章 |
| 改 `public/css/my.css`、`themes/matery/_config.yml` | 「改样式」 | 下次构建被冲掉；改 `themes/matery/source/css/`、`_config.matery.yml`；赛道配色在 `tech.css` |
| 退役词顺手写回来 | 「就一个词」 | 术语守卫整树扫，红了才知道；替代词与豁免规则见守卫那篇 |
| 把产物提交上去 | `source/`、`public/` 都在眼前 | gitignore 拦着；抽帧图、成片同样不入库 |
| commit 里引用了后续 commit 才有的文件 | 单看没事 | 干净检出上测试红；`git worktree add` 验「只含它自己」的检出 |

---

## 七、相关阅读

- [从母稿到页面](./docs-to-public-pipeline.md) —
  场景一第 4 步那串命令背后的完整链路：五道工序各干什么
- [源码引用闸门](./source-citation-gate.md) —
  写内核线文章时另一道闸门：`file:line` 引用怎么被逐条核对
- [内容单元与内容契约](../L2-content-model/content-unit-and-contract.md) —
  front matter 字段由谁说了算、为什么 `platforms` 不写就不进候选集
- [成长路线：顺序怎么来的](../L4-info-architecture/journey-path-growth-order.md) —
  场景二第 3 步归的那张分期表，为什么顺序是从提交记录量出来的
- [历史赛道与收起来的阶段](../L4-info-architecture/history-tracks-and-display-stages.md) —
  `tracks` 与 `history.tracks` 两层的分工：搬进历史不等于删

读懂了这篇，往站上加内容就是照单子走的事；
读不懂的是哪一步，回去看链路那篇对应的那道工序。
