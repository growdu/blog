---
description: "三个只改「怎么展示」、不改「属于哪」的开关：历史合集分层、display_stages 收起、spine 主线链。以及为什么它们必须分开于 match 这一个键。"
tldr: "历史分层把合集收进一级页面，display_stages 只铺开前几段，spine 决定哪几篇是主线。三者都不动归属、不动 permalink —— 这正是它们能反复调而不需要重做迁移的原因。"
difficulty: 3
---

# 只切展示，不动归属

| 编写人 | 编写时间 | 适用版本 |
| --- | --- | --- |
| growdu | 2026-12-07 | 17 个合集（11 当前 + 6 历史）· 114 个系列 · 3 个只切展示的开关 |

前两篇讲的是**信息架构的两条轴**和**物理目录怎么跟规则表合成一套**。
那两篇讲的都是「一篇文章属于哪里」——那是**归属**问题。

这篇讲的是另一类问题：**归属定了之后，怎么把它摆出来**。

信息架构里有三个开关专门干这件事，它们有一个共同的不变量：

> **只切展示，不动归属。**
> 文章归属、permalink、发布幂等键、归档页的反查表，一个都不变。

这个不变量不是「恰好没变」，是**设计出来的**——
也是它们能被反复调、反复推翻还不需要重做一次迁移的原因。

---

## 一、三个开关

| 开关 | 在规则表的哪 | 改的是 | 不改的是 |
| --- | --- | --- | --- |
| **历史分层** | `tracks` vs `history.tracks` | 首页画哪几个合集、总览页怎么分组 | 每篇文章的归属与 permalink |
| **`display_stages`** | 合集级的一个整数 | 路径页铺开到第几个系列 | 归属、permalink、`learning.json` |
| **`spine`** | 系列级 / 合集级的独立键 | 哪几篇是「主线章节」、谁是谁的下一篇 | 归属 |

三者都是「摆法」，不是「归属」。但它们各自解决的是不同的问题。

---

## 二、历史分层：把收起来的合集收进一个二级页面

2026-12-03 起，学习路径分成两层：

```json
{
  "tracks": [ ...11 条在更新的... ],
  "history": { "tracks": [ ...6 条不再更新的... ] }
}
```

现在 `history.tracks` 里是六条：`distributed`（分布式与集群）、
`linux`（Linux 与网络）、`dataplane`（数据面：DPDK · VPP）、
`engineering`（工程与语言）、`life`（人生与成长）、
`blogging`（博客与自媒体）。合计 25 个系列、330 篇。

它们**一篇没删**。变化只有两处：

1. **首页只画当前合集**。历史内容不再摆在首页的面板上——
   面板底下留一个入口，指向 `/learning/history/`，
   那六个合集是它的**二级页面**。
2. **搬家不改规则**。这六个合集当年搬家时，
   `id`、系列与匹配规则**一个字没改**。
   所以每篇文章的归属、permalink 与发布幂等键都不变。

第 2 条是关键，也是它能这么便宜的原因。

### 「归属零变化」这句话，是怎么验的

这里要说一件必须诚实交代的事。

规则表的 `note` 里写着「归属零变化这件事是验过的，不是推的——
见 `tests/test_learning_path.py` 的归属对照守卫」，
`README.md` 也写着「逐篇比对验过的」。

**实际上并不存在这样一个「归属对照守卫」。**
我 grep 过跟这件事相关的六个测试文件全部 108 个测试函数
（`test_learning_path.py` 41 个、`test_learning_path_tree.py` 17 个、
`test_journey_path.py` 12 个、`test_review_records.py` 25 个、
`test_terminology.py` 7 个、`test_internal_links.py` 6 个），
没有一条是「拿改动前后的归属快照做差分」的。

现在有的守卫验的是**当下的一致性**，不是**改动的无害性**：

- 每篇文章恰好归一类（`test_no_article_lands_in_two_places`）；
- 每篇文章都有专属规则、兜底吸收 0 篇；
- 每篇文章在渲染出的页面里恰好出现一次；
- 归档页的反查表覆盖每一篇；
- 分类链是三级、每级与目录对得上；
- 每条重定向的目标真实存在。

这些都很硬。但它们**不能**证明「这次改动没让任何一篇文章换了归属」——
那需要的是一份改动前的快照，而仓库里没有。

所以准确的说法是：

> **归属零变化是这次改动当时的实测结论，不是今天有守卫在持续保证的性质。**
> 当年那次回填是人工逐篇比对做的（那次确实比对了）；
> 但这个保证没有变成机器约束，所以下一次改规则表时它就不再自动成立。

这条讲出来不是挑刺，是**这类文章该有的诚实**：
一个「零变化」的断言，如果有守卫守着，写「守卫验过」；
没有守卫守着，就写「当时人工比对过」，并把「补一条守卫」列成待办。

补法其实不难：把归属快照存成一份 JSON（`rel → track/stage`），
每次改规则表时跑一次差分，差集非空就红。
但它需要一份**基线**，而基线必须是「当前这一版」——
所以这条待办的正确做法不是凭记忆写个数字，而是先落一份快照文件。

---

## 三、`display_stages`：路径只铺开前几段

> **2026-12-10 更新（第三次迭代后的最终形态）**：首页改版为**三级导航**
> （设计：`review/specs/2026-12-10-home-learning-collection-navigation-design.md`；
> 曾试过 4–6 条策展精选，按用户决定回退——**全部 13 个当前合集照旧展示**）
> —— 每张卡上**保留系列牌**
> （上限回到 `home_stage_limit`，但升为**全局默认**：规则表顶层一键管全部
> 精选卡），且**每个系列牌可点**——直达系列页里该系列的锚点
> （`render_track` 在每个系列标题前输出 `<a id="stage-<id>">`）；
> 超出上限的系列折进「更多 N 个系列」，点击在卡内展开全部。
> 导航从此三级：首页（合集入口 + 精选卡）→ 合集（`/learning/` 全目录）→
> 系列页（L1–Lxx 全量与介绍）。`display_stages` 管**路径页**铺几段
> （机制保留，当前没有合集在用）。
> 2026-12-09 那次「postgresql 路径页全铺」的结论不变。

> **2026-12-09 更新（已被 12-10 改版部分取代）**：`postgresql` 撤掉了 `display_stages` —— 路径页
> （`/learning/postgresql/`）从此**完整铺开全部 20 个系列**，同合集的
> 「全部文章」页随之不再生成（路径页本来就是全部了）。首页那张卡片的
> 截断曾改由新键 **`home_stage_limit`** 管（12-10 随首页精选改版退役）。
> `display_stages` 管**路径页**铺几段（机制保留，当前没有合集在用）。
> 本节往下讲的是
> `display_stages` 的机制与当年那次取舍，例子里的 postgresql 数字
> 是 2026-12-05 ~ 12-09 期间的历史状态。

合集会长。`postgresql` 这个合集有 **20 个系列、198 篇**，
全铺开的话路径页有 115 个标题——首页那张合集卡片要竖排 20 行。
一个「路径」页面长得像目录，就不再是路径了。

所以规则表里给合集加一个整数：

```json
{ "id": "postgresql", "display_stages": 8, ... }
```

意思是「学习路径只铺开前 8 个系列」。现在的效果：

| | 系列 | 篇数 |
| --- | --- | --- |
| 路径页铺开 | L01 – L08 | 59 |
| 收起来 | L09 – L20 | 139 |

收起来的 12 个系列去了同合集的**「全部文章」页**
（`/learning/postgresql/all/`），那一页按系列列全 20 个系列 198 篇。

### 「只切展示」具体指什么

`display_stages` 只影响**路径页渲染时铺开哪几段**。下面这些一个都不动：

- **文章归属**——分类器照样把它归到 `postgresql/L14`；
- **permalink**——文章地址照旧；
- **`learning.json`**——归档页靠它反查每篇文章的合集与系列，
  它必须覆盖**每一篇**，包括被收起来的那 139 篇。
  少写一篇，那篇文章在归档页上就没有合集标签和配色；
- **可达性**——被收起来的文章去了「全部文章」页，一篇没删、没藏。

所以这条守卫存在：**被收起来的文章必须仍然能从「全部文章」页到达**
（`test_the_hidden_articles_are_reachable_from_the_all_articles_page`），
而且「全部文章」页必须从路径页和总览页都链得到
（`test_the_all_articles_page_is_linked_from_the_path_and_the_overview`）。

### 一个被踩过的坑：这个页面该写在哪

「全部文章」页在 Hexo 源目录里必须写成 `all/index.md`，不能写成 `all.md`。

原因很具体：Hexo 对 `source/` 里的 `.md` **直接产同名 `.html`**
（`all.md` → `all.html`，地址成了 `/learning/postgresql/all.html`），
套一层目录才是 `/learning/postgresql/all/`。
合集页本身也一样（`index.md` → `index.html` → `/learning/postgresql/`）。

这个坑有个专门守卫钉着（`test_the_all_articles_page_is_written_where_hexo_wants_it`）——
因为它属于那种「改对了没人夸，改错了没人知道」的类别：
链接照样通，只是地址多一个 `.html`。

### 为什么 homepage 卡片也要有上限

> **2026-12-10 第三次迭代后的答案**：上限还需要，而且升级了 ——
> `home_stage_limit` 从单合集键升为**规则表顶层的全局默认**（8），
> 对全部 13 张卡生效；系列牌不再是死标签，而是**链接**（直达系列页里
> 该系列的锚点）；「更多」展开的超额系列牌同样是链接。
> 守卫：`test_the_track_cards_show_clickable_stages_and_a_series_link`、
> `test_the_stage_chips_have_their_layering_and_expand_state`、
> `test_the_homepage_panel_renders_the_curated_featured_tracks`。
> 下面是前两代做法的记录（第二代的「更多」展开交互沿用至今，
> 第一代的单合集配置已被全局键取代）。

**第二代（2026-12-09 ~ 12-10）**：首页卡片不读 `display_stage_count`，
改读 `home_stage_limit` —— 超出上限的系列牌折进「更多 N 个系列」，
点击展开/收起。这样「路径页铺几段」与「首页卡片铺几段」各归各的键，
postgresql 全铺路径页的同时，首页卡片照旧收着。

**第一代（2026-12-05 起）**：`display_stages` 同时被首页合集卡片读，
`data/learning.json` 里每个合集带一个 `display_stage_count`，
卡片只显示这个数，不显示 20。守卫叫
`test_the_homepage_card_respects_the_display_limit`，
和 `test_the_path_page_never_exceeds_the_display_limit` 是一对。
理由是同一条：**路径与卡片是给人看导航的，不是清单**。

当年 `display_stages` 还被首页合集卡片读：
`data/learning.json` 里每个合集带一个 `display_stage_count`，
卡片只显示这个数，不显示 20。

守卫叫 `test_the_homepage_card_respects_the_display_limit`，
和 `test_the_path_page_never_exceeds_the_display_limit` 是一对。
理由是同一条：**路径与卡片是给人看导航的，不是清单**。

---

## 四、`spine`：哪几篇是主线

`spine` 是规则表里一个**独立于 `match` 的键**。

- `match` 决定「这篇文章落在哪一段」；
- `spine` 决定「这一段里哪几篇排在最前面当主线」。

渲染时主线文章单独成节「主线章节」置顶，其余列在「延伸阅读」
与「其它材料」下面。**不改变任何一篇文章的归属**——
只是把这一段的读法摆到明面上。

### 为什么用 `path_exact` 而不是 `path_prefix`

规则里写的是精确路径，不是路径前缀：

```json
{ "path_exact": "source-tracks/postgresql/L14-replication-logical/learning-path/13-logical-replication",
  "next": "source-tracks/postgresql/L06-access-index/learning-path/10-advanced-topics" }
```

因为 `postgresql-logical-replication-end-to-end` 与
`postgresql-logical-replication-end-to-end-flow` 是**两篇不同的文章**——
前缀会同时命中两篇。这是个很小但很致命的坑：
前缀匹配错了，多出来的那篇会被判成主线。

所以主线的每一条规则都必须指到**恰好一篇**——
守卫 `test_every_spine_rule_points_at_one_article_of_its_own_stage`
就是钉这个的。

### 主线是一条链，不是 14 篇散装

合集级的 `spine` 除了指向前驱，还显式声明 `next`：

```text
L01 编译与代码布局 → L01 进程架构 → L03 存储抽象 → L03 缓冲管理
  → L10 查询流水线 → L06 B 树索引 → L04 堆与 MVCC → L05 锁与并发
  → L09 WAL 与恢复 → L09 崩溃恢复 → L13 物理复制 → L14 逻辑复制
  → L06 进阶专题 → L18 列存
```

**14 篇散在 10 个系列里**（L01、L03、L04、L05、L06、L09、L10、L13、L14、L18），
如果只做段内导航，读者读到段尾就断了——「下一篇读什么」没有答案。
所以主线必须是**全局首尾相接**的。

守卫 `test_the_track_spine_is_one_unbroken_chain` 钉住四件事：
第一篇没有前驱、末篇没有后继；每篇恰好一个前驱一个后继（首尾除外）；
没有环；后继声明指向的必须是链上的文章。

再往下还有两条：一条查**段内**的前后章导航渲染出来没有
（`test_the_spine_renders_prev_and_next_links`），
一条查**链本身连续**（`test_the_spine_chain_is_continuous`）。

### 三种角色

主线的对立面是「这一段里其它那些文章」。它们有两种角色：

| 角色 | 是什么 | 渲染成 |
| --- | --- | --- |
| **主线**（spine） | 有序的连续阅读，有前驱与后继 | 「主线章节」置顶 |
| **专题**（topic） | 独立深潜，可以单独读 | 「延伸阅读」 |
| **素材**（material） | 内部设计稿、分支源码解读、选型对比 —— 不是给读者走的阅读路径 | 「其它材料」 |

优先级是 **主线 > 素材 > 专题**（`TIER_ORDER`）。
这个顺序有点反直觉，值得解释一句：

规则的分类是**自顶向下**跑的（系列 → 子阶段），
子阶段的规则会**再判一次**角色。
如果子阶段没声明 tier，就不该把父系列判出来的「素材」降回「专题」——
那等于子阶段的规则把素材层的标记**擦掉**了。所以取更「重」的那个。

素材层现在有 **30 篇**，来源分三类：
内部设计稿 20 篇、分支源码解读 3 篇、选型对比 7 篇。

这一层最有价值的一点是：**它给「不是给读者走的」那部分文章一个正当位置**。
没有它，这些文章要么混在主线里稀释主线，要么被删掉。

---

## 五、为什么这三个开关必须分开于 `match`

`match` 回答「属于哪」，那三个开关回答「怎么摆」。

把它们混在一起会出两类事：

**一是「改摆法要重做归属」。** 如果 `display_stages` 表达的也是「属于哪」，
那么从 8 改成 10 就意味着两篇文章换了归属——
permalink 要重算、幂等键要重算、归档页要重算。
而实际上它只是「路径页多铺两段」。

**二是「归属要跟着摆法漂」。** 如果 `spine` 也表达归属，
那么「把某篇从主线里拿掉」就会让它不再属于这个系列——
一篇文章「在不在主线」居然能决定它「属不属于这段」，
这个模型就没有稳定的归属可言。

所以 `match` 是**唯一的归属来源**，
另外三个键都只往展示层写。

这三条不变量都被守卫钉住：

- 归属唯一：`test_no_article_lands_in_two_places`、
  `test_every_article_is_classified`；
- 展示不影响可达：`test_the_hidden_articles_are_reachable_from_the_all_articles_page`；
- 展示不影响归属：`test_every_spine_articles_are_all_marked_as_spine`、
  `test_every_leaf_has_exactly_one_role`（每篇文章恰好一个角色）。

---

## 六、一条待办

前面第二节说了：「归属零变化」目前**没有守卫**。

这一节的待办就是把它补上：

1. 落一份归属基线快照（`rel → track / stage`），跟着规则表走；
2. 改规则表时跑一次差分，**差集非空就红**；
3. 差分要区分两种情况——「某篇文章换了归属」是**要拦的**，
   「某篇文章从规则里删了」也是**要拦的**（它会变成孤儿），
   只有「新加了一篇文章」是正常的增量。

第 3 条是重点：差分不能只比「谁在哪儿」，
还要比「谁不见了」——**少一篇和换一篇是两种不同的错误**，
而后者更隐蔽：页面照样完整，只是某篇文章悄悄换了家。

---

## 相关阅读

- [分类不是导航，学习路径才是](./category-restructure-and-learning-path.md) —
  两条轴的分界，以及「每篇文章都必须有规则」
- [把 `docs/` 的目录重排成学习路径的镜像](./docs-tree-to-learning-path-mirror.md) —
  物理目录怎么搬成规则表的形状
- [把 705 篇文章排成一条线](./journey-path-growth-order.md) —
  第二根轴：不是按学科，是按走过的顺序
- [源码引用闸门](../L3-build-pipeline/source-citation-gate.md) —
  另一个「机器替人记」的机制，以及它的四类静默跳过
