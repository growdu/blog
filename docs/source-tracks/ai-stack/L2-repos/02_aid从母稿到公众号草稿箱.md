---
description: "aid 图文线：一条 config.json 缝读母稿树，validate-tree 七条守卫先拦，编译成内容单元再交给平台 adapter——公众号 adapter 的发布链路与实测口径逐条拆。"
tldr: "aid 只有一条缝：config.json 指母稿树。先过母稿树闸门（七条守卫，判据是数据），再编译成 build/units 内容单元，adapter 只读单元不读母稿。公众号线自动化终点是草稿箱（freepublish 48001），幂等靠内容指纹，重跑零接口调用。"
difficulty: 3
---

# aid：从母稿到公众号草稿箱

| 编写人 | 编写时间 | 适用版本 |
| --- | --- | --- |
| growdu | 2026-12-21（2026-12-22 改稿：补开篇定位、加链路图、拆两段超长段、去加粗、结尾换成产物清单 + 下篇链接） | aid 仓 2026-12 工作区副本（公众号链路已用真实账号实测） |

aid（aidoc）是图文线：把母稿树送到各大文档博客平台上去。
它的主要活儿是平台适配加样式美化——每个平台一套 adapter，
把同一篇母稿裁成那个平台收的形状。视频平台不在它的地盘
（那在 aiv / aiu），它只管图文。

本文替读者解决的事：一篇母稿要变成公众号草稿箱里的一篇稿，
中间要过哪几道关口、每一道关口拦的是什么、哪一步是机器做的、
哪一步必须人点。读完能照着这条链路自己排错——是闸门拦的、
是编译没重跑，还是平台本身不给权限。

## 一、输入：一把钥匙，一个路径

aid 对上游只有一条缝：母稿树在哪儿。地址写在仓根 `config.json`：

```json
{ "docs": "../aik/docs" }
```

没有环境变量，没有第二把钥匙。读取器只有一份，
读坏了报 `ConfigError`（退出码 1），目录不在报退出码 2
（前置条件不满足）——是如实的报错，不是坏了。

两个入口脚本同时收显式路径（`validate-tree.py <母稿树>`、
`build-content-units.py --docs <母稿树> --units <产物目录>`）：
调用方传显式路径时不读 `config.json`。配置文件里的值只是
不带参数直接跑时的缺省——缺省指错了地方，退出码 2 会说实话。

## 二、母稿树闸门：七条守卫，判据是数据

编译之前先过闸门 `tools/validate-tree.py`。母稿树长什么样
（哪一层是分类页、哪些名字是保留名、每层要不要 `_index.md`）
写在 `rules/docs-tree.json`——规则只有一份，编译器与闸门读同一张表。

守卫检查的典型问题：

| 守卫 | 拦什么 |
| --- | --- |
| 目录链 | 每一层目录都要有 `_index.md` 分类页，断了编译就推不出分类链 |
| 撞地址 | 文件名不能跟分类页/文章抢同一个地址 |
| 分类页字段 | `_index.md` 要有 title + cascade 分类，且 title 与分类名一致 |
| 字段上限 | description ≤ 150 字、tldr ≤ 120 字等 |

闸门不通过就退出码 2——它宁可拦住，也不让一份形状不对的树
进编译产出一份看起来能发的东西。

## 三、编译：adapter 读的是内容单元，不是母稿

```bash
python3 tools/build-content-units.py --docs <母稿树> --units build/units
```

编译器把母稿编成内容单元，写在 `build/units/`（产物，不入库）。
单元 id 有三种形态，都从相对路径直接推出：

| 母稿形态 | 位置 | 单元 id |
| --- | --- | --- |
| flat 稿 | `docs/<名>.md` | `<名>` |
| bundle 稿 | `docs/<名>/index.md`（自带素材） | `<名>/index` |
| 分类页 | `docs/<名>/_index.md` | `<名>/_index` |

分类链从各级 `_index.md` 的 `cascade.categories` 推导——
一级目录是分类，二级是系列，逐层累加。

adapter 真正读的东西是内容单元。母稿改了重编一遍，单元就是最新的；
编译器改了没重编，署名这类字段会留旧的——所以发布前永远先重跑编译器。

## 四、平台适配：一平台一份 adapter

`platforms/` 下三个平台各一个目录：`blog/`（站点）、`toutiao/`（头条号）、
`wechat/`（公众号）。它们互不引用，各自对着 `build/units/` 工作，
发布状态写各自的 `outbox/`。

图文契约层（`publish/publishkit/`）管跨平台共通的事：
能力模型、内容契约、发布清单、调度、退出码表。

## 五、公众号 adapter：自动化能到的最远一步

公众号是实测最充分的一条链路（`platforms/wechat/`）。下图是这一条链路的
五个环节与分界：前三步机器做，第三步之后的「发表」归人。

```mermaid
flowchart LR
    D["母稿树 docs/"] --> G["闸门 validate-tree 七条守卫"]
    G --> C["编译 build-content-units"]
    C --> U["内容单元 build/units"]
    U --> W["wechat adapter 转 HTML"]
    W --> A["上传图片/封面 存正文图"]
    A --> B["draft/add 建草稿"]
    B --> H["人工点发表"]
```

发布链路：`stable_token` 取凭据 → `media/uploadimg` 转存正文图 →
`material/add_material` 传封面 → `draft/add` 建草稿（改稿走
`draft/update` 就地更新，不建第二篇）。

自动化的终点是草稿箱：`freepublish/submit` 用真实账号实测返回
48001 api unauthorized（该账号无发表权限），最后「点一下发表」由人完成。
工具不假装这一步能自动化。

### 拆篇口径

默认上限 400000 字符——草稿箱旧稿 395846 实证可发，
一篇一大稿（旧线同款粒度）；更小粒度用 `--max-length` / `WX_MAX_LENGTH`
覆盖。

分篇预算按渲染体积估算——深色代码卡的逐行标记和缩进展开
都算进去，裸字符预算在卡片形态下会让每一篇都超限。

### 标题模板与深色代码卡

blog 导出器口径（2026-12 移植进 aid）：标题是 `{合集}｜{系列}.{NN} {标题}`——
排位 `NN` 来自知识树（`L15.23` = 系列 `L15` 的第 23 篇），
走可选的 knowledge 缝读取；文件名的数字前缀（`02_`）是兜底序号来源。

代码块是深色滚动卡片（`#0d1117` 深底 + 语言标签栏 + 逐行 `<p>`——
微信实测剥 `<pre>` 内换行、忽略 pre-wrap，逐行结构是手机端必然分行的唯一形态），
行内 code 配 Consolas 样式。文末是站内导航块：合集/系列归属 + 前后篇 + 原文引导。

### 幂等有三层状态

运行时账本（`out/state.json`，指纹 + media_id，重跑零调用）
→ 批次台账（`platforms/ledger/<合集>-<系列>.json`，随 git 记录哪些
created / updated / claimed）→ 草稿箱真相（`reconcile` 对账兜底）。

`claim` 把先于台账存在的存量草稿按标题反查母稿接进台账，
后续批量在原稿上就地更新。

一个实测坑：真正的账本在 `out/state.json`，outbox 只是快照——
陈旧 media_id 会让 publish 永远「复用」一份早已手删的草稿（draft/get 报 40007），
清掉对应条目即可。批量按知识树序（合集 order → 系列序 → 文档排位）推进，
与站上的阅读结构同序。

### 实测钉死的口径

官方字段表有两处是错的，以下以实测为准：

| 事项 | 实测结论 |
| --- | --- |
| 标题上限 | API 实测 85 字符（86 报 45003），后台编辑器 64——官方写的 32 是错的。工具取 64，超长按内容裁剪而非拒绝 |
| 正文上限 | 字段表写「少于 2 万字符」也是错的：API 实测收下 10 万且不截，草稿箱更有 395846 字符的旧稿实证 |
| 外链图片 | 微信会静默删除非 mmbiz 的图——工具下载转存，转存失败降级为可见提示 |
| 分类/合集 | 接口层面做不了（`draft/add` 无 category 字段）；分类标签、合集清单、导览文章都能自动生成，平台上的归属人工勾选 |
| 失败行为 | 退出码 3、`publish_id` 不写、错误不吞——不静默成功 |

环境变量：`WX_APPID` / `WX_APPSECRET`（凭据不入库）、
`SITE_URL`（拼「阅读原文」，没有它拒绝发布退出码 2）、
`WX_MAX_LENGTH`、`WX_COVER`、`WX_NOTIFY`。

依赖刻意压到最少：pygments（服务端代码高亮）、pillow（图片）、
node + mermaid-cli（mermaid 转 PNG）、本机 Chrome/Edge（渲染），
其余全用标准库——front matter 手写解析，HTTP 用 urllib，
multipart 自己拼。

## 上手命令

```bash
python3 tools/validate-tree.py <母稿树>            # 闸门
python3 tools/build-content-units.py --docs <母稿树> --units build/units

cd platforms
python3 -m wechat.cli scan           # 盘点：哪些篇能发，为什么不能
python3 -m wechat.cli convert <slug> # 只转 HTML，不调接口
python3 -m wechat.cli publish <slug> # 转换+上传+建草稿（自动化最远一步）
python3 -m wechat.cli batch --dry-run --new-only
python3 -m wechat.cli status         # 全部文章的发布状态
```

`<slug>` 是单元 id（相对 `build/units/` 去 `.md`）。

## 核心机制总结

- 一条缝一把钥匙：`config.json` 指母稿树；入口都收显式路径。
- 闸门先于编译：七条守卫，判据是 `rules/` 里的数据，不过就退 2。
- adapter 读单元不读母稿：单元是产物不入库，发布前先重编。

## 可带走的产物

一篇稿发不出去时，按这张表定位：

| 现象 | 查哪一层 | 判据 |
| --- | --- | --- |
| 报 `ConfigError`（退出码 1）或退出码 2 | 输入 | `config.json` 的 `{"docs": …}` 指错，或目录不存在 |
| 闸门报错，退出码 2 | 母稿树形状 | `rules/docs-tree.json` 那七条守卫：目录链、撞地址、分类页字段、字段上限 |
| 发出去的稿署名/分类是旧的 | 编译 | 没重跑 `build-content-units.py`——adapter 只读 `build/units/`，不读母稿 |
| 发布卡在最后一步，提示无权限 | 平台 | `freepublish/submit` 实测 48001 api unauthorized，自动化终点就是草稿箱 |
| 重跑又调了一遍接口 | 运行时账本 | `out/state.json` 里的指纹与 media_id；outbox 只是快照 |
| 一直「复用」一份已删草稿，报 40007 | 运行时账本 | `out/state.json` 里的陈旧 media_id，清掉对应条目 |
| 标题被砍半发出去 | 标题上限 | 工具取 64（后台编辑器口径），API 实测上限 85 |

排查顺序：闸门 → 编译 → adapter → 平台。前三层都是本地可复现的，
只有最后一步的失败可能是平台权限问题。

下一篇：[aiv：从母稿到成片](./03_aiv从母稿到成片.md)
—— 换到视频线：缝从一条变成两条（母稿树 + model.json），
闸门也从「形状对不对」变成「字段认不认」。
