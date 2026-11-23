# weixin — 博客到公众号的转换与自动发布

把 `source/_posts/` 下的博客文章转换成公众号可直接发布的 HTML，并推送到公众号草稿箱。

## 现状

- 语料：**569 篇**文章、7689 个代码围栏（mermaid 1280）、13512 行表格、568 张图、1208 处站外链接
- 合规：**558 篇可发布**——标题超长按内容裁剪、正文超长自动拆篇；只有「拆不开」和「正文为空」的 11 篇会被拒
- 正文上限：**60000 字符**（渲染后的 HTML），可配（`--max-length` / `WX_MAX_LENGTH`，实测天花板 100000）；读者看到约 1.5 万字，草稿总数从 1484 篇降到 736 篇
- 测试：**484 个**，全绿，不依赖网络；**Windows / macOS / Linux 上都能跑**
- **发布链路已用真实账号实测**：`stable_token` / `media/uploadimg` /
  `material/add_material` / `draft/add` / `draft/update` 全部通过，草稿已进草稿箱；
  `freepublish/submit` 返回 **48001 api unauthorized**——该账号没有发表权限，
  最后「点一下发表」由人完成
- **分类与合集**：平台没有开放接口（`draft/add` 无 category 字段、`api.weixin.qq.com`
  无对应端点、合集只收已发布文章），但**分类标签、合集计划、合集导览文章、
  后台勾选清单**都能自动生成。合集导览文章已用真实账号建过草稿并回读校验
  （0 个 class、0 个外链锚点、0 个残留占位符）。见
  [docs/04-分类与合集.md](docs/04-分类与合集.md)
- **批量与自动**：`batch` 把存量文章批量变成草稿（一篇长文拆成多篇后，
  一次全量约 **1750 次**接口调用，微信每日上限 2000，所以要分批跑）；
  `auto-draft` 是本机定时任务，`docs/` 一变就重新生成
  并推进草稿箱。见 [docs/05-批量与自动.md](docs/05-批量与自动.md)

## 实测结论速查

| 事项 | 结论 |
| --- | --- |
| **标题上限** | **API 实测 85 字符**（86 报 `[45003] title size out of limit`），**后台编辑器 64**——官方字段表写的 32 **是错的**。工具取 64，超长标题**按内容裁剪**而不是拒绝 |
| **正文上限** | 字段表写「少于 2 万字符」，**也是错的**：API 实测收下 10 万字符且一字不截，后台编辑器也确认过不截断（2026-11-14）。工具默认取 **60000 字符**（读者约 1.5 万字），`--max-length` / `WX_MAX_LENGTH` 可改；**上限进了内容指纹**，改了就重刷 |
| IP 白名单填哪个 IP | **以 `40164` 报错里的为准**。走分流代理时 `curl ifconfig.me` 拿到的不是微信看到的那个 |
| `stable_token` 的凭据字段名 | 用 **`secret`**，不是文档写的 `appsecret`（只发 appsecret 会被回 `41004`） |
| `media/uploadimg` 的 token 位置 | 走 **query 参数** `?access_token=`，`Authorization` header 对这两个老接口无效 |
| 外链图片 | 微信会**静默删除**非 mmbiz 的图片。工具会下载并转存，转存失败的降级为可见提示 |
| 幂等 | 同一篇跑两次复用同一个 `media_id`，不产生第二篇草稿 |
| 失败行为 | 退出码 3、`publish_id` 不写、错误不吞——不会静默成功 |
| 分类 / 合集 | **接口层面做不了**：`draft/add` 无 category 字段，`api.weixin.qq.com` 无对应端点，合集后台只收**已发布**文章。工具负责内容与清单，平台上的归属仍需人工勾选 |
| 草稿内容改了怎么办 | 调 `draft/update` **就地更新**，不是 `draft/add` 新建——否则草稿箱里会留一份旧版本 |
| 批量重跑贵吗 | **不贵**：内容没变的文章在上传任何一张图之前就被指纹挡掉，第二遍跑接口调用数是 0 |

## 文档

| 文档 | 内容 |
| --- | --- |
| [docs/00-文章盘点.md](docs/00-文章盘点.md) | 564 篇全量统计、三层合规闸门、超限文章的本质问题 |
| [docs/01-转换规则.md](docs/01-转换规则.md) | Markdown → 公众号 HTML 的逐条规则、链接降级、图片两段式、mermaid 降级、体积预算 |
| [docs/02-接口与发布.md](docs/02-接口与发布.md) | 6 个微信接口、字段限制、token 选型、publish_status 状态机、三层幂等、错误码 |
| [docs/03-试点记录.md](docs/03-试点记录.md) | 单篇实测数据、mermaid 成功/失败两条路径、Phase 0 接口实测清单 |
| [docs/04-分类与合集.md](docs/04-分类与合集.md) | 分类与合集的平台边界（实测探测）、分类标签、合集计划、导览文章、后台勾选清单 |
| [docs/05-批量与自动.md](docs/05-批量与自动.md) | 批量回填的配额账、自动进草稿的定时任务、幂等的三层、草稿就地更新、与跨平台调度的分工 |
| [docs/06-超长文章拆分.md](docs/06-超长文章拆分.md) | 正文上限的实测与可配置、切点阶梯、装箱、框架开销、渲染后再切 |
| [docs/12-标题裁剪与封面.md](docs/12-标题裁剪与封面.md) | 标题上限的实测与更正、按内容裁剪的规则、封面卡（900×383） |
| [docs/13-品牌形象.md](docs/13-品牌形象.md) | 名片卡与落款、摘要取材的四级来源与守卫、全语料品牌覆盖率实测 |
| [docs/10-设计.md](docs/10-设计.md) | 设计规格（语料盘点 → 模块规格 → 风险） |
| [docs/11-实施计划.md](docs/11-实施计划.md) | 实施计划 + **试点后的修订记录**（哪些假设被推翻） |

## 依赖

| 依赖 | 用途 |
| --- | --- |
| Python 3.11+ | 运行时 |
| pygments | 代码服务端高亮（已装） |
| pillow | 图片压缩与尺寸（已装） |
| pytest | 测试（已装） |
| node + `@mermaid-js/mermaid-cli` | mermaid → PNG（唯一需额外安装的） |
| 系统 Chrome 或 Edge | SVG / mermaid 渲染用的浏览器（Windows 下从 Program Files 找，macOS 下用 app bundle） |

除上面这些外只用标准库：front-matter 是手写解析器，HTTP 用 `urllib`，multipart 编码自己拼。

## 快速开始

```bash
# 1. 生成 source/_posts/（首次或改动 docs/ 后，约 3 分钟）
python3 tools/sync-hexo.py

# 2. 盘点：哪些文章能发，哪些不能，为什么
cd weixin && python3 -m wechat.cli scan

# 3. 复算全语料统计（docs/ 里每个数字的出处，约 4.5 秒）
cd weixin && python3 -m wechat.cli audit

# 4. 转换（不调接口，只产出 HTML）
cd weixin && python3 -m wechat.cli convert <slug>
```

## 命令

| 命令 | 作用 |
| --- | --- |
| `scan` | 逐篇盘点，输出合格/不合格清单 |
| `audit` | 复算全语料统计与 HTML 合规检查 |
| `convert <slug>` | 转换一篇，产出 HTML 到 `out/` |
| `publish <slug>` | 转换 + 上传 + 建草稿（**本号自动化能到的最远一步**） |
| `publish <slug> --publish` | 额外提交发表（该账号会返回 48001，无权限） |
| `categories [名称]` | 列出分类及文章数，或某一个分类下的文章 |
| `collections [名称] [--write]` | 列出合集；`--write` 写出导览文章与后台勾选清单 |
| `publish-collection 名称` | 把合集导览文章推进草稿箱 |
| `batch` | **批量**把文章推进草稿箱（`--dry-run` / `--new-only` / `--changed-only` / `--limit`） |
| `auto-draft` | 新文档自动进草稿箱（定时任务用：变了就重新生成，再批量推进） |
| `reconcile` | 对账：草稿箱与账本对齐，清理「草稿已被手删」的记录（`--dry-run`） |
| `dedup` | 查草稿箱里的重份、孤儿与越界（`--apply` 才真删，`--before 日期` 连旧草稿一起清） |
| `status` | 查看所有文章的状态 |

`<slug>` 是文章相对 `source/_posts/` 的路径去掉 `.md`，例如
`source-tracks/postgresql/logical-replication/postgresql-logical-replication-add-guc`。

全局选项（`--posts-dir` / `--out-dir` / `--source-url` / `--category-tag` /
`--max-length` / `--topics-file` / `--any-topic`）写在子命令前后都行。

### 主题白名单

草稿箱是给读者看的目录，不是语料的镜像。**哪些文章能进草稿箱由
`weixin/topics.json` 说了算**——那是唯一的出处，代码里不留副本，改规则不用
改代码。

一条规则由四种判据组成，命中任意一条就算属于这个主题：

| 判据 | 含义 |
| --- | --- |
| `categories` | 分类链里的分类名。最接近「这篇文章讲什么」 |
| `keywords` | slug 或标题里出现的词，不分大小写。补散落在别处的文章 |
| `paths` | slug 的路径前缀。分类名会改，目录结构不会 |
| `slugs` | 直接点名。兜住标题和内容都不带关键词的那几篇 |

```json
{
  "topics": {
    "postgresql": {
      "categories": ["PostgreSQL"],
      "keywords": ["postgresql", "pgsql", "opengauss", "openguass", "dcf"],
      "paths": ["source-tracks/postgresql/"],
      "slugs": ["distributed/ha-and-dr/tptc"]
    }
  }
}
```

- **配置不在就停下来报错**：不知道「哪些文章能发」的时候，退回「全发」比停
  下来糟得多。确实想全发就加 `--any-topic`。
- **空主题表不是「全发」**：那说的是「什么都不属于任何主题」，于是什么都不发。
- **被过滤掉的会说清楚**：控制台印数量和头几条，全量清单落在
  `out/topic-filtered.json`。
- **闸只管新文章，管不到旧草稿**：闸上线之前就躺在箱里的文章，它拦不住——那些
  草稿不会自己消失。`dedup` 管这个：认得出是哪篇文章、又不在白名单里的草稿，
  算**越界**，一并清掉。
  - **认不出是哪一篇的不算越界**：合集导览的链接指向分类归档页，它本来就不
    是一篇文章。「认不出」和「不该在」是两件事。
  - **白名单不在就不删**：`dedup` 先读规则再动线上，不知道哪一篇该留的时候
    宁可停下报错——删错了没法撤回。

### 按日期清旧草稿

`dedup --before 2026-11-14` 把这个日期之前改过的草稿一并清掉（`--apply` 才
真删）。

- **「多老」按最后修改时间算**：草稿箱只给得出「最后修改时间」，给不出「创建
  时间」。改过一次的老草稿算新的——它的内容是新的。
- **日期是本机时区的零点**：`2026-11-14` 指 11 月 14 日 00:00 之前。
- **日期写错了就停下报错**，不当成「没有日期」——日期写错还照删，删掉的就不是
  「14 号之前」那些了。
- **不给 `--before` 就没有「过期」这回事**：年龄不是删除理由。

## 环境变量

| 变量 | 说明 |
| --- | --- |
| `WX_APPID` | 公众号 AppID |
| `WX_APPSECRET` | 公众号 AppSecret（**不要提交到仓库**） |
| `WX_SOURCE_URL` | 站点根 URL，用于拼「阅读原文」，默认 `https://growdu.cn` |
| `WX_COVER` | 封面图路径（未指定时依次取文章首张本地图、首张外链图、**本地生成的封面卡**、仓库自带默认封面） |
| `WX_NOTIFY` | 通知通道：`serverchan` / `wechat_work` / `webhook` |
| `WX_NOTIFY_KEY` | 通知凭据：SendKey / webhook key / 完整 URL |
| `WX_MAX_LENGTH` | 每个草稿的正文上限（渲染后的 HTML 字符数），默认 `60000`；命令行 `--max-length` 优先 |

凭据也可以放进 `weixin/secrets.json`（已在 `.gitignore` 里），避免 secret 落到
shell 历史里。格式见 `secrets.example.json`：

```json
{
  "appid": "wx1234567890abcdef",
  "appsecret": "你的 AppSecret"
}
```

优先级：**命令行参数 > 环境变量 > `secrets.json`**。用 `--secrets-file` 指定别的路径。

合集的手工配置放在 `weixin/collections.json`（同样是本地文件，已 gitignore），
格式见 `weixin/collections.example.json`。文件不存在时，合集按分类自动生成。

### 草稿就绪通知

这个账号发不了表（个人主体被回收了发表接口权限），最后那次点击必须由人做。
所以草稿建好时推一条通知到手机，省得你回后台看。

```bash
export WX_NOTIFY=serverchan
export WX_NOTIFY_KEY=SCTxxxxxxxx     # https://sct.ftqq.com 扫码登录即可生成
```

| 通道 | 凭据 | 说明 |
| --- | --- | --- |
| `serverchan` | SendKey | 直推微信，免费额度每天 5 条（够日更一篇） |
| `wechat_work` | 群机器人 webhook key | 企业微信群机器人 |
| `webhook` | 完整 URL | 任何接受 `{"title","body"}` 的 endpoint（Bark、Discord 等） |

- 新建草稿时通知一次；**复用已有草稿不重复打扰**
- 通知失败只打印警告，**不影响发布结果**
- 不配置就完全安静——没通知不是错误

### 凭据从哪来

登录 [微信公众平台](https://mp.weixin.qq.com/) → 左侧「**设置与开发**」→「**基本配置**」：

| 要的东西 | 在哪 | 注意 |
| --- | --- | --- |
| 开发者 ID (AppID) | 页面右侧「开发者ID」 | 直接可见，`wx` 开头 |
| 开发者密码 (AppSecret) | AppID 下方，点「重置」（首次是「启用」） | 管理员扫码确认，**只显示这一次**，当场复制 |
| IP 白名单 | **在 AppSecret 下方** | 必须先启用 AppSecret，白名单入口才会出现 |

白名单里填的是**调用接口这台机器的公网出口 IP**（不是微信的服务器 IP）。
本机出口 IP：`curl ifconfig.me`。填错会报 `40164 invalid ip not in whitelist`，
报错信息里会带上微信实际看到的那个 IP，直接把它加进去即可。

> ⚠️ **机器上走了代理的话，`curl ifconfig.me` 查到的未必是微信看到的那个**。
> 分流代理对不同目标会用不同出口。实测本机 `curl` 是 `43.166.8.75`，微信看到的
> 是 `171.213.162.214`——照抄报错里的 IP，别照抄 `curl` 的。
> 详见 [docs/02-接口与发布.md](docs/02-接口与发布.md)。

## 实现现状

| 段 | 模块 | 状态 |
| --- | --- | --- |
| 发现 / 校验 | `posts.py` | ✅ 硬限制、permalink、摘要 |
| 解析 | `mdparse.py` | ✅ 纯函数 |
| 渲染 | `render.py` | ✅ inline style，0 个 `class`，原始 HTML 会清洗 |
| 高亮 | `highlight.py` | ✅ Pygments，nowrap + noclasses |
| mermaid | `mermaid.py` | ✅ 失败显式降级为源码块 |
| 资产 | `assets.py` | ✅ 压缩到 ≤ 1 MB、封面裁剪框、外链图下载 |
| 接口 | `publish.py` | ✅ 7 个接口，错误不吞 |
| 幂等 | `state.py` | ✅ 三层键（正文指纹含分类标签） |
| 通知 | `notify.py` | ✅ Server酱 / 企业微信 / 通用 webhook |
| 分类 / 合集 | `collection.py` | ✅ 分类标签、合集计划、导览文章、勾选清单（**平台上的归属仍是人工**） |
| 站点复用 | `hexo.py` | ✅ 复用 `sync-hexo.py` 的 slugize，分类归档路径与站点一致 |
| 批量 / 定时 | `cli.py` | ✅ `batch` 批量建草稿、`auto-draft` 定时自动进草稿（launchd 模板在 `deploy/`） |
| 拆分 | `split.py` | ✅ 超上限的文章按标题边界拆成多篇，编号 + 衔接；上限可配（`--max-length`） |
| 审计 | `audit.py` | ✅ 复算全语料统计与 HTML 合规检查 |
| 浏览器 | `chrome.py` | ✅ 跨平台找 Chrome/Edge；无头截图用独立 profile，参数写不对会换写法重试 |
| 锁 | `locking.py` | ✅ 独占锁：Windows 走命名互斥量，Unix 走 flock |
| CLI | `cli.py` | ✅ scan / audit / convert / publish / categories / collections / publish-collection / batch / auto-draft / reconcile / dedup / status |

## 测试

```bash
cd weixin && python3 -m pytest tests -q
```

测试不依赖网络：微信接口用本地假 HTTP server 模拟（绑定 `127.0.0.1`）。

套件本身是**跨平台**的，Windows 上也能全量跑：锁在 Windows 上是命名互斥量而不是
`fcntl`，浏览器从 `Program Files` 里找，子进程的输出两端都按 UTF-8 对齐。
`tests/test_portability.py` 盯着这些规矩——谁再把 `fcntl` 写回文件头，
或者用 `os.kill(pid, 0)` 问进程活性，测试会当场拦下。

## 边界

- **发布在本地执行**：微信后台要求调用机出口 IP 加白名单，GitHub 托管 runner 的 IP 是动态的。
- **默认只到草稿箱**：2025-07 起部分账号类型的发表接口返回 `48001`，草稿箱天然是人工审批点。
- **正文上限是工具的选择，不是平台的限制**：API 实测收下 10 万字符且一字不截（官方字段表写的「2 万字符」是错的），后台编辑器也确认过不截断。默认取 60000 字符，折合读者约 1.5 万字；**上限进了内容指纹**，改了就必须重刷草稿。
- **正文为空的文章不发**：源文件里只剩 front matter 的文章（11 篇）会做成一个没有正文的空壳草稿，现在直接跳过并记下原因；以前留下的空壳用 `python3 weixin/tools/prune-empty-drafts.py` 清。
- **超限文章跳过**：渲染后正文超过上限的文章会被记录但不发，不做截断。**标题超长的不跳过**——按内容裁剪到 64 字符，原标题进摘要。
- **mermaid 渲染失败会显式降级**为源码块并记入报告，不会静默丢图。
- **全流程幂等**：正文指纹 / `media_id` / `publish_id` 三层键，重复执行不会发两遍。
- **草稿箱里有同一篇时，就地更新而不是新建**：账本是不入库的文件，换台机器
  就没了；所以还有第二道防线——按「阅读原文」链接 + 分片号认领草稿箱里已有的
  那一份（文章搬过家、链接过期时按标题兜底，标题同名认不出就不认）。
- **主题闸只拦新文章**：闸上线之前就躺在箱里的文章，闸拦不住那些草稿；`dedup`
  的「越界」清理管这个——认得出是哪篇文章、又不在白名单里的草稿一并清掉。认不
  出是哪一篇的不清：合集导览不是一篇文章，「认不出」不等于「不该在」。
- **分类与合集只能自动化到内容层**：公众号没有开放的分类 / 合集接口，合集还只收已发布文章。工具生成分类标签、合集计划、导览文章和后台勾选清单；**把文章挂到平台上的合集对象上，仍需在后台人工勾选**。
- **`out/state.json` 不能删**：它是幂等账本。删掉之后所有文章会被当成没发过，批量重跑会在草稿箱里**再建一整套重复草稿**。清理 `out/` 时用 `git clean -xdf -e weixin/out/state.json`。
