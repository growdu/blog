---
description: "aiu 上传线：成片之后的一切——三个平台三份平级 adapter、能力即数据的 capability.toml、出包不裁剪、浏览器自动化 prepare/人工发表/mark 回填、assets.json 回接知识体系。"
tldr: "aiu 管发出去：出包（封面+文案+清单）→ 浏览器自动化 → 人工确认发表 → 回填状态。元数据只读不补默认、文案超限不裁剪；平台限额写在 capability.toml（视频号 16 字标题是实测）；视频号无公开接口走 manual 档；抖音禁站外链接是唯一简介例外。"
difficulty: 2
---

# aiu：把成片发上平台

| 编写人 | 编写时间 | 适用版本 |
| --- | --- | --- |
| growdu | 2026-12-21（2026-12-22 改稿：补开篇定位、加出包到回填链路图、拆长段、去加粗、结尾换成产物清单 + 回总览链接） | aiu 仓 2026-12 工作区副本（独立成仓后首版） |

aiu（aiupload）是上传线：把已经成好的片子发到三个视频平台上
（视频号 / B 站 / 抖音）。流程是：成片 → 出包（封面 + 文案 + 清单）
→ 浏览器自动化上传 → 人工确认发布 → 回填状态。
成片不在本仓——渲染在 aiv；aiu 只管发出去。

本文替读者解决的事：一条成片发出去之前要备齐哪几样东西、
每个平台的脾气差在哪、哪一步是机器能做的哪一步必须人点。
读完能对着 `capability.toml` 查清一个平台的限额与自动化档位，
也知道发布包长什么样、状态该回填到哪里。

## 一、三个平台，三份平级 adapter

`channels/`（微信视频号）、`bilibili/`、`douyin/` 三个目录平级，
互不引用，各自只读共享模块 `pyv/`（epmeta / preflight / lineage / sources）。

为什么互不引用：三个平台的脾气没有共同抽象——视频号压根没有面向
普通创作者的公开接口，B 站有 API 但权限没开通，抖音禁站外引流。
强行抽一层「平台基类」，每个平台的例外都会变成 if 分支。
平台之间不是共用，是复制；真正共用的只有 `pyv` 里那几样
（元数据、preflight、来源行）。

能力即数据：每个平台的限额与自动化档位写在
`capabilities/<平台>.toml`，平台规则变了改这里，不改 Python：

```toml
id = "channels"
name = "微信视频号"
kind = "video"
auth = "none"              # 视频号发布不要任何凭据
automation = "manual"      # 出包 + 人工点发布——平台没开放接口，这条改不动

[limits]
title_chars = 16           # 投稿页实测原话「标题超过16字限制」
description_chars = 1000
```

这些数字大多是实测来的，不是抄官方口径：标题 16 字是投稿页
原话（公开口径有 20/22/34 三种说法，全不对）；顺带实测出
标题超限时「保存草稿」按钮直接变灰；封面槽位实测是 3:4 与 4:3，
公开口径里的 6:7/16:9/9:16 都不对。每条数值带 `verified` 日期。

## 二、出包：元数据只读，文案超限不裁剪

```bash
cd channels && python -m channels.cli package <期号>
```

出包 = 成片变体 + 封面 + 文案 + 清单，落
`artifacts/<合集>/<系列>/<期>/packages/<平台>/`。

两条铁规矩：

- 元数据只读 `publish/<文档id>.json`（身份 = 文档 id，期号已退役）：
  缺一个字段就报错，不静默补默认值——发布的自我介绍不该有
  「默认值」这种东西。
- 文案超限不裁剪：报错去改元数据。标题被砍一半发出去，
  比这次发不出去糟糕得多。

清单给出来源行（合集 / 系列第 N/M 章 / 来源文章 / 前后期），
措辞对齐公众号文末导航块；B 站与视频号的简介末尾附系统生成的
落地链接——由 `media/assets.json` 的 `source_refs`（指向
合集 → 系列 → 文档）生成，不手写。抖音是唯一例外：平台禁站外引流，
简介不附链接，来源只进清单与 meta.json。

标题有公众号同款模板（B 站完整形态、视频号/抖音紧凑形态），
偏差由检查器告警——历史期次不回改，新期照模板写。

## 三、浏览器自动化：probe → prepare → 人工发表 → mark

下图是出包之后的四个环节。第三步是人为的：自动化只把一切填好，
发表这个动作永远留给人。

```mermaid
flowchart LR
    V["成片 aiv 产出"] --> P["出包 package 封面/文案/清单"]
    P --> B["prepare 浏览器自动化 填表+截图 不发表"]
    B --> H["人工在平台上点发表"]
    H --> M["mark published 回填状态"]
    M --> L["落地链接 由 assets.json 生成"]
```

```bash
cd automation
python3 -m browser.cli probe      # 打开平台页面，扫码，dump 页面结构
python3 -m browser.cli prepare <期号> --cdp http://127.0.0.1:9334
#   上传 + 填表 + 截图，【不发表】
# → 人工在平台上点发表
python -m channels.cli mark published <期号> --url <链接>   # 回填状态
```

设计要点：

- prepare 与 submit 分开：默认动作停在「填好一切但没发表」，
  发表永远是人的决定。B 站走 `bilibili-draft` 进草稿箱，同一个思路。
- 选择器表是数据：`automation/selectors/<平台>.json`，平台改版后
  用 `probe` 重新探页面结构，改表不改代码。
- 失败要说清三件事：不静默成功、不静默截断——每处失败都写清
  想要什么、试过哪些选择器、失败时页面在哪（截图）。
- 登录态等同凭据：`automation/profile/` 不入库。
- 执行器不 import adapter：回填快照靠调外部命令
  （`python3 -m channels.cli mark published …`）——状态层与平台层
  靠文件对话，层间零 import。

## 四、回接知识体系：每条视频可追溯

`media/assets.json` 是媒介资产登记表：每条视频的 `source_refs`
指向 blog 仓的合集 → 系列 → 文档，落地 URL 由它生成。
blog 仓的地址写在 `aiu/blog.toml`（取值顺序：`BLOG_ROOT` 环境变量 >
配置 > 兜底），知识树与母稿树都不复制进 aiu——指过去，读文件。

守门：

```bash
python3 tools/check-media-assets.py                # 有 error 退出码非零
python3 tools/check-media-assets.py --suggest-titles  # 模板建议标题
```

本机产物分三棵树：产出物（成片变体）按 合集/系列/期 落
`artifacts/`；中间产物（storyboard/build/抽帧）落 `work/`
（可整树清空重算）；发布包收在期目录里，状态快照在各包的
`outbox/`。入库的只有事实（元数据、登记表、状态约定），不是产物。

## 上手命令

```bash
# 出包与状态（在对应 adapter 目录下）
cd aiu/channels && python -m channels.cli package <期号>
python -m channels.cli status <期号>
python -m channels.cli mark published <期号> --url <链接>

# 浏览器自动化
cd aiu/automation && python3 -m browser.cli doctor   # 环境自检
python3 -m browser.cli probe                         # 探页面结构
python3 -m browser.cli prepare <期号> --cdp http://127.0.0.1:9334

# 登记表守门
python3 tools/check-media-assets.py
```

## 核心机制总结

- 三份平级 adapter：不共用抽象，只共享 `pyv`；平台的例外留在平台目录里。
- 能力即数据：限额与档位在 `capability.toml`，数值以实测为准并记日期。
- 发表是人的决定：prepare 停在草稿，状态靠 `mark` 回填，登录态不入库。

## 可带走的产物

发之前对着这张表过一遍：

| 要做的事 | 在哪 | 判据 |
| --- | --- | --- |
| 查一个平台的限额与自动化档位 | `capabilities/<平台>.toml` | 数值以实测为准，带 `verified` 日期；视频号 `automation = "manual"`、`title_chars = 16` |
| 备文案与清单 | `publish/<文档id>.json` | 只读：缺字段报错，不补默认值；文案超限报错，不裁剪 |
| 准备发布包 | `python -m channels.cli package <期号>` | 落 `artifacts/<合集>/<系列>/<期>/packages/<平台>/` |
| 平台改版后修自动化 | `automation/selectors/<平台>.json` | 先 `probe` 探页面结构，改表不改代码 |
| 上传但先不发表 | `python3 -m browser.cli prepare <期号>` | 停在填好一切，发表由人点 |
| 回填发布状态 | `python3 -m channels.cli mark published <期号> --url <链接>` | 状态层与平台层靠文件对话，层间零 import |
| 查落地链接从哪来 | `media/assets.json` 的 `source_refs` | 指向合集 → 系列 → 文档，URL 生成不手写；抖音禁站外链接是平台规矩 |

排查顺序：先看 `capability.toml` 里的限额对不对（超限要在出包前改文案），
再看元数据字段齐不齐，再跑 `prepare`。平台侧的失败只在最后一步暴露，
而且三份 adapter 的失败长得都不一样——这也是不做「平台基类」的原因。

回到总览：[总览：四个仓怎么协作](../L1-map/01_总览四个仓怎么协作.md)
—— 四条线走到这里就齐了：那条总图上的每一条边，
现在都有了对应的文件地址、闸门与实测口径。
