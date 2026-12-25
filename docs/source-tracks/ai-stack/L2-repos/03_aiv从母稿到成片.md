---
description: "aiv 视频线：两条缝（母稿树 + model.json）、期号 front matter 白名单、三档口播稿共享骨架、YAML 1.2 读法收口、VT/VV 两层审校——从母稿到成片的每道闸。"
tldr: "aiv 只有两条缝：母稿树（aik.toml/AIK_DOCS）与人物模型（AIM_MODEL），读不到报错退出。母稿带 episode 字段才进期号线；一期=一个档位目录，short/mid/full 共享 skeleton.yaml；骨架按 YAML 1.2 core 读。统一入口 ./bin/aiv，29 条命令。"
difficulty: 3
---

# aiv：从母稿到成片

| 编写人 | 编写时间 | 适用版本 |
| --- | --- | --- |
| growdu | 2026-12-21（2026-12-22 改稿：补开篇定位、加母稿到成片链路图、拆四段超长段、去加粗、结尾换成产物清单 + 下篇链接） | aiv 仓 2026-12 工作区副本（验收数字 2026-12-12 重测） |

aiv（aivideo）是视频线：把上游的母稿树变成视频。
流程是母稿 → 口播稿 → 审校 → 成片——成片之后的事（出包、上传）
不归它，那是 aiu 的活。

本文替读者解决的事：一篇母稿变成一条能发的片子，
中间要过哪几道闸、每道闸读的是母稿的哪几个字段、
哪些失败是「当场停」哪些只是「降级出片」。读完能对着
`./bin/aiv` 的命令表自己跑一遍，也知道出片前为什么必须先审校。

## 一、输入只有两样：母稿树 + 这个人

aiv 对上游只开两条缝，多一条都要先想清楚（守卫在
`tests/test_seams.py`）：

| 缝 | 地址 | 环境变量 |
| --- | --- | --- |
| 母稿树 | `aiv/aik.toml` 的 `[aik].docs`（指子树，不指仓根） | `AIK_DOCS` |
| 人物模型 | `aiv/video/config.toml` 的 `[model].path` | `AIM_MODEL` |

模型是契约，不是素材：读不到、读不了、schema 不认识，
报错退出——不存在「没有形象，照样出片」。模型里声明的素材文件不在
才是降级（不画形象、不带品牌片），`doctor` 单独报。

母稿树按目录协议读：`docs/<分类>/<内容>/<文档>.md`，每层都要有
`_index.md` 分类页，目录链断了就是错误——分类链靠它逐层推导。

## 二、母稿的哪几样被读

aiv 只读母稿的三样，其余一概不碰。

**1. 内容块（画面契约的 `ref`）**。母稿里三类块可以直接变成画面：
`mermaid` 围栏、其余代码围栏、连续的表格行。画面契约用
`ref: {doc, nth}` 指它们——`doc` 相对母稿树，`nth` 从 1 起。

指错了当场报错：母稿没了 `FileNotFoundError`，`nth` 越界
`LookupError`。安静地产出缺画面的片子，比炸掉糟糕得多。

**2. 散文（算字数用的那部分）**。去掉 front matter、标题行、代码块、
表格行之后的非空行；列表的项目符号算进去。

压缩比 = 母稿散文 ÷ 口播字数——代码与表格在成片里是画面，
不是被读出来的字。

**3. front matter 白名单字段**。白名单之外的字段不搬。文档增强组是
`episode` / `episode_no` / `series` / `episode_hook`（20~65 字）/
`episode_duration_s` / `episode_sources` / `episode_repro`。

这组字段全部可选：不是进线的门槛——进线判据是期目录（建目录即登记），
没写增强字段的母稿照样进线；写了的照旧严验，写错报错。

## 三、一期 = 一个档位目录（身份就是合集、系列、文档）

```
script/episodes/<系列>/<合集>/<文档>/<档位>/
```

一个期号 × 一个档位（`short` / `mid` / `full`）= 一个目录，
三档共享同一份 `skeleton.yaml`（讲稿骨架：每段的角色、口播句、
字幕行、画面 ref、`source:` 指回母稿路径）。

骨架的 YAML 有个容易被忽略的坑：按 YAML 1.2 core schema 读，
不是 PyYAML 默认的 1.1。

原因是骨架由平台侧（另一条工具线）写，那边用 `serde_yaml_ng`（1.2 口径）。
两个口径看同一串字不一样——`title: yes` 那边是字符串，按 1.1 读成布尔 `True`；
`params: {at: 12:30}` 那边是字符串，1.1 读成数字 750（六十进制）。

报错不在写入时出现，要到出片中途才炸，所以收口收在读者这头：
宁可当字符串，也不静悄悄改掉写者写的东西。

## 四、审校与渲染

下图是母稿到成片经过的那几道闸。审校与渲染的关系不是「先审后渲」，
而是两层审校各自守一段：文本层守口播稿，成片层守渲染出来的东西。

```mermaid
flowchart LR
    D["母稿树 docs/"] --> S["script new 口播稿 + skeleton.yaml"]
    S --> V1["VT-05 文本层审校 词表与句式"]
    V1 --> V2["VV 成片层审校 字幕/时间码/音画"]
    V2 --> A["video align storyboard"]
    A --> R["video render 逐场景"]
    R --> C["video compose 拼接混音出片"]
    C --> O["成片 交给 aiu"]
```

播放顺序号已退役（2026-12-22）：选题库的连接键从 `epNN` 改为
文档路径（`系列/合集/文档`）——VT-05 数字出处检查按文档找母稿，
稿子里不再写序号。

两层审校，判据是 aiv 自己的（不读上游的检查器、不跨仓对拍）：

- `VT-*` 文本层：口播稿的词表与句式；
- `VV-*` 成片层：字幕宽度、时间码、音画、多音字读音验收。

词表与阈值写死在 `pyv/review.py`，规格在 `video/review/specs/`——
改审校标准 = 改代码 + 改测试，不是改配置。

渲染链：`video align`（按旁白对齐生成 storyboard）→
`video render`（逐场景渲染）→ `video compose`（拼接、混音、出片）。

品牌相关的三件事是可选增强：`brand` 套片头片尾、`nobrand` 出无品牌
导流版、`vertical` 出竖版 9:16。素材缺失不是错误——没配就是不配：
形象不画、品牌片不带、BGM 不铺，流水线照样出片。

## 五、统一入口与能力目录

```bash
./bin/aiv help              # 命令表：哪条接线了、哪条还没
./bin/aiv top capabilities  # 各平台档位/限额/能否直接发表
./bin/aiv top runs          # 运行信封收哪些能力（含审批档位）
```

命令表住在 spec（`spec/03-三模块与交付形式.md` §五），
29 条命令全部接线；`help` 会把没接线的标出来，
调一条没实现的命令会明说并退 1。模块的 CLI 也能直接调
（开发时），但 cwd 是承重结构——模块二要在 `video/pipeline/` 下、
模块三要在 `platform/` 下，规格 §5.4 钉死的。

## 上手命令

```bash
export AIK_DOCS=/path/to/blog/docs       # 母稿树
export AIM_MODEL=/path/to/aim/models/growdu/model.json

cd aiv
./bin/aiv top doctor                     # 三模块环境自检
./bin/aiv script new                     # 建期目录，落口播稿与骨架
./bin/aiv script contract check          # 母稿 front matter 与期目录对得上
./bin/aiv video validate --ep <系列>/<合集>/<文档>/<档位>
./bin/aiv video align / render / compose --ep …
./bin/aiv video review --ep …            # 两层审校
```

## 核心机制总结

- 两条缝：母稿树 + model.json；多一条都要过守卫。
- 契约缺失报错，素材缺失降级：两种失败永远分开。
- 审校判据是自己的一份：不跨仓对拍，改标准就是改代码。

## 可带走的产物

出片前对着这张表过一遍：

| 阶段 | 命令 | 看什么 | 失败的样子 |
| --- | --- | --- | --- |
| 环境 | `./bin/aiv top doctor` | 三模块环境、两条缝指没指对 | 契约读不到就报错退出；素材缺失只是降级，doctor 单独报 |
| 建期 | `./bin/aiv script new` | 期目录 = 一期 × 一档位（short/mid/full） | 目录建了就是进线，不靠 `episode` 字段 |
| 对齐 | `./bin/aiv script contract check` | 母稿 front matter 与期目录对不对得上 | 白名单字段写错即报错；没写不算门槛 |
| 出片 | `video align / render / compose` | 画面 ref（`{doc, nth}`）指没指错 | 母稿没了报 `FileNotFoundError`，`nth` 越界报 `LookupError` |
| 审校 | `./bin/aiv video review` | VT 文本层 + VV 成片层各自的结果 | 阈值写死在代码里，改标准要改代码 + 改测试 |

排查顺序：先 `doctor` 看缝指没指对，再 `contract check` 看字段对不对，
再 `video validate`，最后才 render。骨架 YAML 按 1.2 口径读这条最容易被忽略——
写骨架的一侧用 `serde_yaml_ng`，两边口径不一致时 `title: yes` 会变成布尔。

下一篇：[aiu：把成片发上平台](./04_aiu把成片发上平台.md)
—— 成片出来之后还有一段：出包、浏览器自动化、人工发表、状态回填，
每一步都是平台规矩而不是内容质量。
