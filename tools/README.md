# tools/ —— 内容编译层与校验脚本

`tools/` 是 `docs/`（人写的母稿）与 `source/`（Hexo 源）之间的**唯一通道**，
外加一组校验闸门和服务器运维脚本。约定：

- **只读 `docs/`，只写 `source/`**（`capture-dates.py` / `draft-descriptions.py` 这类
  按需回写 `docs/` 的例外，都有 `--out` / `--write` 显式开关）。
- 流水线脚本全是**纯标准库** Python，CI 上裸 `python3` 直接跑；校验脚本需要的
  额外依赖（`fontTools`、headless Chrome）在使用条目里单独注明。
- 本机系统 Python 是 3.6，跑不动仓库代码 —— 统一用 `.venv/bin/python`
  （或把 `.venv/bin` 放进 PATH）。

脚本分四类：**构建流水线**（CI 每次部署自动跑）、**共享模块**（被上面那些 import）、
**校验与维护**（本地手跑）、**服务器运维**（rsync 到服务器跑）。
每类一张表，每个脚本一节详述。

另外本目录曾有若干**一次性迁移脚本**（目录树搬家、postgresql 合集重排、审校记录
搬家、CDN 本地化），任务完成后已全部移除，台账在 `data/migration/`，
说明见 `data/README.md`。

## 1. 构建流水线（CI 自动跑）

| 脚本 | 什么时候跑 | 干什么 |
| --- | --- | --- |
| `sync-hexo.py` | `npm run sync`；CI 构建第一步 | `docs/` → `source/` 内容编译 |
| `build-learning-path.py` | `npm run sync`；CI | 生成 `/learning/` 合集页 |
| `build-journey.py` | `npm run sync`；CI（先 `--check`） | 生成 `/journey/` 成长路线页 |
| `build-knowledge.py` | `npm run sync`；CI（`runtime` + `pages`） | 知识树的引导、校验与两个构建期产物 |
| `patch-theme.py` | 仅 CI | 给主题打幂等补丁 |
| `copy-vendor.py` | 仅 CI | node_modules 资产拷进 `source/lib/` |
| `subset-icons.py` | 仅 CI，`hexo generate` 之后 | Font Awesome 字体裁剪 |
| `build-search-index.js` | `npm run build`；CI | 构建期建站内搜索索引 |
| `init-gitalk-issues.js` | CI 部署末段（独立 job） | 为新文章预创建 Gitalk issue |

### sync-hexo.py —— 内容编译（整条流水线的地基）

把 Hugo 风格的 `docs/` 母稿编译成 Hexo 源：`source/_posts/`（重建 front matter，
走透传白名单）、`source/images/`（图片路径重写）、以及分类/标签/关于等页面；
旧 URL 的重定向页也由它按 `data/redirects.json` 生成。日期取自 git 历史
（路径在所有分支上的最早提交时间），`data/date-overrides.json` 里的固化值优先。
**改了 `docs/` 或 `data/` 就要跑一次**（`npm run sync`），否则 `source/` 停在上一版。

### build-learning-path.py —— 合集页生成器

按 `data/learning-path.json` 的规则表把全站文章归到「合集 + 系列」，
生成 `/learning/` 总页与每个合集一页。一条文章没被任何规则归上就**非零退出**
——「漏归类」不许悄悄发生。首页卡片网格的列数也是它算的（`_column_count`）。
导入同目录的 `site_root.py`。

### build-journey.py —— 成长路线页生成器

按 `data/journey.json` 的分期把全站文章排成「我走过的顺序」，生成 `/journey/`
总页、5 个期页与一页选修。`--check` 只检查不发车：篇数自洽（各期篇数之和 =
语料篇数 = `date-overrides.json` 条目数）加站内链接死链检查，CI 里先
`--check` 再真跑。必须在 `sync-hexo.py` 与 `build-learning-path.py` 之后、
`hexo generate` 之前。

### build-knowledge.py —— 知识元数据树（四个子命令）

`data/knowledge/` 三级树（合集/系列/文档）的引导与校验：

| 子命令 | 干什么 |
| --- | --- |
| `bootstrap` | 从 docs/ 归类派生登记文件初版（人工策展字段保留） |
| `validate` | 语料全覆盖、引用可解析；本地与 CI 契约测试都跑它 |
| `runtime` | 面包屑快照 `source/_data/knowledge-breadcrumb.json`（文章页第三级导航） |
| `pages` | `/learning/<合集>/<系列>/` 系列独立页 |

`runtime`/`pages` 两个产物缺了会让文章页模板对 null 取下标、hexo 留空页 ——
它们挂进了 `npm run sync` 与 CI，但**新加接线时两处都要挂**（有测试钉着）。
知识树一致性测试 CI 必跳过（无 sync 产物），只有本机跑过 sync 才真正执行。

### patch-theme.py —— 主题幂等补丁

对 `themes/matery/` 做 marker-based 幂等注入：砍掉默认菜单（`_config.matery.yml`
成为唯一菜单来源）、SEO meta、prism/mermaid 注入、Gitalk 评论块、自定义样式、
相关文章、PV、OG 卡片等。**改主题相关的东西改这里，不要手改主题文件** ——
CI 每次部署都重打一遍，手改会被冲掉或双重注入。历史教训：对模板异常 hexo
只打 ERROR 不炸构建、留空页，所以补丁有问题会在后续检查里暴露。

### copy-vendor.py —— 素材搬运

把 logo、打赏图拷进主题 `medias/`，把 prism / mermaid / gitalk / Font Awesome
webfonts 从 `node_modules/` 拷到 `source/lib/`（CDN 本地化后的固定清单；
若存在 `cdn-manifest.json` 会追加，缺了不报错）。在 `sync-hexo.py` 之后跑。

### subset-icons.py —— 字体裁剪

把 Font Awesome 字体裁剪到站点真正用到的码位（TTF，顺手把 CSS 里的 woff2
引用摘掉），省约 240 KB。用法 `python3 tools/subset-icons.py --public public`
（可加 `--theme`/`--css`/`--dry-run`）。内置两道自检（码位本来就在原字体里、
裁完在 cmap 里），不对就放弃裁剪保留原字体；CI 里失败只发 `::warning::`，
绝不上线空白图标。依赖 `fontTools`。

### build-search-index.js —— 构建期搜索索引

站内搜索的索引在构建期建好（原来让访客浏览器现建：18 MB 全文索引冻结主线程
13.2 秒）。读 `public/search.json`，瘦身成约 1.22 MB gzip 的预建索引，
CI 与 `npm run build` 都跑。失败不阻断 —— 浏览器端退回现建索引，慢但能用。

### init-gitalk-issues.js —— Gitalk issue 预创建

Gitalk 用 issue 存评论，文章的 issue 得预先创建、否则评论区报错。
CI 部署后读生成 HTML 里的 `data-gitalk-id`，查重后批量建缺失的 issue
（`GITHUB_TOKEN` 注入）。

## 2. 共享模块

### site_root.py —— 站点路径前缀规则

站点部署在子路径（`/blog/`）下，「链接要不要带前缀、怎么拼」的规则只这一份。
被 `sync-hexo.py`、`build-learning-path.py`、`build-journey.py`、
`check-built-links.py` import，也被 `tests/test_site_root_prefix.py`、
`tests/test_learning_path.py` 直接加载测试。没有 CLI。

### docsource.py —— docs/ 母稿的纯函数解析

front matter 切分（`split_fm`）、标题提取（`front_matter_title` / `extract_title`）、
工程目录排除（`is_excluded_dir`）这类被反复验证过的解析规则，从 `sync-hexo.py`
抽出来放到这里：博客发布链与公众号导出器用**同一套**规则，防止两套实现漂移。
只放纯函数（读字符串返回字符串），读文件/JSON 的逻辑留在各工具里。

### wechat_export/ —— 公众号导出器的实现包

`tools/export-wechat.py` 的模块拆分（设计见 `design/微信公众号适配器设计.md`）：
`model.py`（数据对象与诊断）、`metadata.py`（知识树加载校验选择）、
`markdown.py`（mistune AST → 公众号 HTML）、`assets.py`（图片/链接解析与拷贝）、
`diagrams.py`（mermaid 图渲染成 PNG）、`budget.py`（字数与分篇建议）、
`render.py`（发布包写出）。测试在 `tests/test_wechat_export.py`。它依赖
`mistune>=3.0`（见 `requirements/dev.txt`）；渲染 mermaid 图另需 Node.js（`npx`）
与本机 Chrome/Edge，渲染器是 `npx` 取用的 mermaid-cli，不进 `package.json`
——仓库其它流水线脚本仍是纯标准库，不受影响。

### wechat_upload/ —— 公众号草稿台账与一键上传实现包

与 `wechat_export/` 分层，承接发布包之后的草稿箱上传与入库台账（设计见
`design/微信公众号草稿箱自动上传设计.md` 与 `design/微信公众号草稿台账设计.md`）：
`config.py`（本机未跟踪凭据、固定机器 `allowed_hosts` 校验与脱敏）、
`client.py`（纯标准库 `stable_token` / `uploadimg` / `add_material` / `draft/*` 客户端，
含腾讯云 WAF 501 识别与配额保护）、`images.py`（Pillow 转码压缩 ≤1MB 与 900×383
自动封面卡）、`payload.py`（`{合集}｜{系列}.{序号} {标题}` 模板、字段校验与 URL
替换）、`ledger.py`（纯标准库台账读写、归一化指纹、判定表、`pending` 对账与隔离
`git commit --only`）、`notify.py`（Server酱/企业微信/Webhook 通知）、`upload.py`
（主流程与脱敏报告）。测试在 `tests/test_wechat_ledger.py` 与
`tests/test_wechat_upload.py`（图片处理依赖 `pillow>=10.0`，见 `requirements/dev.txt`）。

## 3. 校验与维护（本地手跑）

| 脚本 | 查什么 | 什么时候跑 |
| --- | --- | --- |
| `check-internal-links.py` | 母稿/产物两测的站内断链 | 改了链接或搬了文章 |
| `check-built-links.py` | 产物侧页内锚点 | `hexo generate` 之后 |
| `check-markdown.py` | docs/ 的 markdown 格式问题 | 预提交 |
| `fix-markdown.py` | 自动修上面那批里安全的问题 | `check-markdown` 报出问题后 |
| `check-mermaid.py` | 渲染不出来的 mermaid 图 | 改了图之后 |
| `check-source-citations.py` | 源码引用逐字核对（闸门） | 动了内核/Redis/DPDK/nginx 线之后 |
| `inline-anchors-to-symbols.py` | 正文行号引用 → 符号锚的迁移 | 清理正文行号（默认 dry-run） |
| `audit-source-refs.py` | 行内引用审计（行号指没指对 / 符号在不在） | 闸门过了之后的加深体检 |
| `fix-source-anchors.py` | 锚注释行号漂移的机械修复 | 闸门报漂移之后 |
| `review-check.py` | 审校机械信号（AIF/SEQ/STR…） | 改稿定优先级 |
| `sync-review-scope.py` | 审校台账整表重算 | 加删文章之后 |
| `capture-dates.py` | 发布日期固化/校验（安全网） | 搬家前后；日期条目跟文章同 commit |
| `draft-descriptions.py` | 起草文章摘要 | 想补 description 时 |
| `export-wechat.py` | docs/ → 微信公众号发布包 | 要往公众号发文章时 |
| `upload-wechat-draft.py` | 微信公众号草稿箱一键上传与增量同步 | 固定机器上一键把新/改稿推到草稿箱 |
| `wechat-ledger.py` | 微信公众号草稿台账管理与校验 | 查账、对账、搬家迁键、删稿归档 |

### check-internal-links.py —— 站内断链闸门

查母稿侧（`docs/`）与产物侧（`source/`，要先 `npm run build`）的站内链接和
图片引用，断一条退出码 1。常用：

```bash
.venv/bin/python tools/check-internal-links.py --docs-only   # 只查母稿侧
.venv/bin/python tools/check-internal-links.py               # 两边都查
```

另有 `--public-only`、`--json`、`--max N`。tests 直接把它当模块加载测内部函数。

### check-built-links.py —— 产物侧页内锚点检查

`hexo generate` 之后查生成站点里的页内死锚（`#…`）。作用域（`life/gaokao`
段）动态发现，加文章不用改它。`tests/test_site_root_prefix.py` 加载它验证
`site_root` 前缀规则在产物侧的落实。

### check-markdown.py / fix-markdown.py —— markdown 格式查与修

`check-markdown.py` 扫 `docs/**/*.md` 的格式问题（front matter、链接、转义、
空文件、围栏无语言等）出报告；`fix-markdown.py` 只修其中**安全**的几类
（无用转义、三连空行、围栏缺语言），空文件只列出不碰。只动 `docs/`，
不碰 `source/_posts/`（那是编译产物）。

### check-mermaid.py —— mermaid 图渲染体检

解析失败的 mermaid 图在页面上只显示一行提示、不报错，「图坏了」是隐形的。
这个工具起 headless Chrome 把 `public/` 里的图逐个真渲染一遍，量出渲染不出的
图和原因：`--list` 逐条列出、`--filter PREFIX` 圈范围、`--json` 存档、
`--timeout` 控制整体超时。依赖 headless Chrome；tests 引用它的解析逻辑。

### check-source-citations.py —— 源码引用闸门

「每一行代码引用都能当场核对」是内核/Redis/DPDK/nginx 这些线的卖点，这个闸门
逐条核对：引用的文件在不在源码树里、行号在不在射程内、代码块逐字抄的那几行
跟源码对不对得上。**必须按赛道跑**（`--docs docs/source-tracks/<赛道>`），
不带 `--docs` 会丢掉赛道配置：

```bash
.venv/bin/python tools/check-source-citations.py --docs docs/source-tracks/redis
```

另有 `--source`（指源码树）、`--kernel-tree`、`--extra-prefix`、`--root-file`、
`--audit-anchors`、`--audit-inline-lines`、`--quiet`。

2026-12-30 起正文里的行号引用逐步改成**符号锚**（`src/dict.c:160` →
`src/dict.c:dictAdd`）：代码已经贴在文章里，函数名就在眼前，行号是多余的。
闸门相应多认一条**行内符号引用**，核「文件在不在、符号在不在文件里」
（标识符边界，不是子串）。块首锚注释**保留行号**——逐字核对靠它。
`--audit-inline-lines` 是这次迁移的验收手段、也是防回潮的守卫：把正文里
还残留的行号引用（含裸文件名的、以及只剩冒号和行号的 ``（`:1184`）``）
全端出来，不用源码树就能跑。

### inline-anchors-to-symbols.py —— 正文行号引用迁移

把正文（围栏外）里的 `path:行号` 改成 `path:符号`，符号从源码树反推
（散文里已经写出的名字 → 行号所在的最外层函数 → typedef 收尾 → 文件作用域
定义），每一步都过标识符边界的存在性校验。默认 `--dry-run` 只出工单，
`--apply` 只写「可机械改」那一类；表格整列行号、散文「第 N 行」、mermaid
节点里的行号一律列进人工清单。围栏内的块首锚一个字不碰。

```bash
.venv/bin/python tools/inline-anchors-to-symbols.py \
    --source /work/ai/cwork/nginx --docs docs/source-tracks/nginx --report /tmp/工单.txt
```

`--source` 必须显式给（不带时闸门默认仓库根，引用会全报「文件不存在」）。
用哪棵树与闸门 docstring 里那张表一致。

### audit-source-refs.py —— 行内引用审计

闸门管「引用还在不在」，这个管**行内引用**指没指对：还没迁移的行号引用
（散文里的 `` `src/foo.cc:123` ``）按容差 `--tol`（默认 ±3 行）核对行号；
已迁移的合集则审**正文符号引用**——这个符号在文件里有没有非注释的出现
（机械迁移挑中过注释里的词，闸门查存在性时它是绿的）。`--source` 指源码树、
`--docs` 圈文章范围。体检必须按赛道跑，否则赛道配置全丢。

### fix-source-anchors.py —— 锚注释机械修复

闸门只报不改；失效引用的大头是行号漂移（抄的几行还在，位置挪了）。这个工具
把文章抄的片段在源码里重新定位，按定位结果改锚区间。默认只报告，
`--apply` 才落盘；`--mark-elided`/`--mark-excerpt`/`--widen-elided` 处理省略
与节选标注，参数口径与闸门一致（`--source`/`--docs`/`--kernel-tree` 等）。

### review-check.py —— 审校信号

把 `review/README.md` 里的机械指标变成可复现信号（AI 味 `AIF-*`、顺序承诺
`SEQ-*`、章节结构 `STR-*`…），**给改稿排优先级**，不是发布闸门。
`python3 tools/review-check.py docs/ <文章>`，`--json` 出机器格式、`--out` 落盘。

### sync-review-scope.py —— 审校台账重算

审校台账（`review/scope/`、`review/INDEX.md`）里全是**派生数**，人手写必过期
且过期不报错。这个脚本按 docs/ 实况整表重算并回写（清掉指向已删文章的排除
条目等）。**加删文章后必须跑**，手改数字会被测试打回。`--dry-run` 先看 diff。

### capture-dates.py —— 发布日期固化（安全网）

文章日期取自 git 历史，`git mv` 之后「最早提交」会变成搬运那次，全站日期一起
跳。这个工具在搬家**前**把每篇的日期固化进 `data/date-overrides.json`：

```bash
.venv/bin/python tools/capture-dates.py --out data/date-overrides.json    # 固化
.venv/bin/python tools/capture-dates.py --check data/date-overrides.json \
    --map data/migration/tree-migration.json                              # 搬后校验
```

**坑**：新文章还没 commit 就跑 `--out`，日期会被永久钉在 fallback 上；
日期条目必须跟文章进同一个 commit（commit → `--out` → amend 是安全闭环）。
`--show <路径>` 单看几篇。

### draft-descriptions.py —— 摘要起草

很多文章的 `description` 是履历句（「理顺结构与定位…」）或干脆没有。这个工具
从正文抽第一个真正的段落当候选摘要，产出复核表（`--out`，默认
`review/description-drafts.md`）。默认只出表；`--write` 才回写 front matter，
且不碰人工写过的（`--overwrite` 才覆盖）。

### export-wechat.py —— 微信公众号发布包导出

把 `docs/` 母稿整理成能在公众号编辑器粘贴、预览的独立发布包。**只生成
待人工导入的产物**——不登录、不上传、不发布，也不改写 `docs/`。方案见
`design/docs适配微信公众号方案.md`，实现设计见 `design/微信公众号适配器设计.md`，
**操作手册见 `design/微信公众号导出器使用说明.md`**。

    python3 tools/export-wechat.py --article docs/source-tracks/vllm/L1-getting-started/learning-path/01-编译与代码地图.md
    python3 tools/export-wechat.py --series vllm:L1        # 一个系列 + 系列导读
    python3 tools/export-wechat.py --collection vllm       # 整个合集 + 各级导读
    python3 tools/export-wechat.py --article <path> --check   # 只校验不落盘
    python3 tools/export-wechat.py --article <path> --offline # 不联网

产物在 `.wechat-export/<run-id>/`（gitignore）：每篇一份 HTML 中间稿
（浏览器打开按手机宽度预览，全选复制即导入）、`assets/` 资源包、
`manifest.json`（层级/命名/资源映射/统计）、`report.json`（机器可读诊断）、
`README.md`（给编辑者的操作步骤）。

行为要点：

- 命名按「合集 → 系列 → 文章」三级模型生成（`vLLM 源码内核｜L1.01 编译与代码地图`），
  序号取系列内 `order` 排序后的连续编号（作者稳定的全局编号原样保留）；非 `published`
  条目默认不进清单（`--include-unpublished` 显式豁免，标为草稿）。
- mermaid 图导出时渲染成 PNG 放进 `assets/`（mermaid-cli 10.9 线经 `npx` 取用、
  驱动系统 Chrome/Edge；结果按源码指纹缓存在 `.wechat-export/cache/`）。渲不出
  来的、或 plantuml 这类没有渲染器的图**不允许**把源码当正文发布：报
  `CONVERT_DIAGRAM_UNSUPPORTED` 错误（带文件行号与原因），正文里留可见占位。
- 站外链接不留在正文（公众号正文里站外地址不可点）：只留文字加序号，地址按
  序号收进文末「参考链接」，计入字数。
- 宽表（>4 列或单元格过宽）自动降级为按行字段列表并告警；本地图片按内容
  哈希拷进 `assets/`；外链图片下载进包（清单记着来源地址，版权仍由人工确认），
  下不到的报错并留占位。`--offline` 不联网：外链图保留原地址并告警。
- 站内链接经知识树 `source → permalink` 映射为绝对 HTTPS 地址
  （`--base-url` 缺省读 `_config.yml` 的 `url`）；映射不到的告警。
- 字数口径：缺省上限 **50000 字（官方客服口径，2026-12-13 核实，非官方文档
  公示条款）**，`--max-chars N` 可覆盖；超限在 `--check` 下非零退出、普通导出
  保留包但页面标红。另有**技术实测**的粘贴正文 HTML 字节闸口（约 10MB 硬限、
  8MB 提醒，无官方依据，超限按错误处理）。两个口径在 manifest/report 里分列
  来源，不互相冒充。`--split-suggestions` 输出章节边界的分篇建议（只建议，
  不自动拆）。
- 退出码：0 干净；1 有错误（或 `--strict` 下有告警）；2 用法错误。

### upload-wechat-draft.py —— 微信公众号草稿箱一键上传

只在绑定好的固定机器上执行，范围止于草稿箱（不发表、不群发、不删草稿）。
设计见 `design/微信公众号草稿箱自动上传设计.md`：

```bash
# 首次初始化：生成 .wechat-export/accounts.json（权限 600，绑定当前主机名，不进 git）
python3 tools/upload-wechat-draft.py --init-config --account <账号别名>

# 一键预览（默认 dry-run，不写远端）
python3 tools/upload-wechat-draft.py --sync

# 一键增量同步（新建未传 + 就地更新改过的草稿 + 自动生成封面 + 隔离 commit 台账 + 手机通知）
python3 tools/upload-wechat-draft.py --sync --upload --yes

# 指定单篇 / 系列 / 合集上传（可加 --limit N 分批控每日配额）
python3 tools/upload-wechat-draft.py --article docs/.../index.md --upload
python3 tools/upload-wechat-draft.py --series postgresql:L14 --upload --update-existing --limit 10
```

行为要点：

- 标题统一为 `{合集}｜{系列}.{序号} {文章标题}`（如 `vLLM 源码内核｜L1.01 编译与代码地图`），
  从标题直接看出发布顺序；默认按 64 字上限阻断超长标题，`--trim-title` 可自动裁剪。
- 正文图经 Pillow 转码压缩到 JPG/PNG ≤ 1MB；封面按 `--cover` > front matter `cover` >
  自动生成 900×383 封面卡的顺序取用（`--no-auto-cover` 关闭自动封面）。
- 默认 dry-run 只预检；`--upload` 才写远端，非交互环境须显式 `--yes`。`--sync` 模式下
  母稿指纹、标题与导出版本都没变且远端同步的文章走快车道直接跳过（零图片上传调用）。
- 写入协议：先落 `pending` 再调 `draft/add|update`，成功写 `ok`；业务错回滚、超时保留
  `pending`（下次 `--resume` 自动对账，绝不重复建稿）；`draft/update` 被腾讯云 WAF 拦截
  （正文含 SQL DDL 时）自动改走 `draft/add` 并把旧 `media_id` 归档进 `previous_media_ids`。
- `--upload` 强制校验本机主机名在 `allowed_hosts` 内（未绑定直接拒绝），开跑前检查台账
  无未提交改动且本地不落后上游分支（`--resume` / `--skip-sync-check` / `--no-fetch` 可调）。
- 每轮输出脱敏 JSON 报告到 `.wechat-export/reports/<run-id>.json`；台账改动隔离自动
  `git commit --only`（不 push，`--no-commit` 可关）；配置了通知通道则推手机通知。

### wechat-ledger.py —— 微信公众号草稿台账管理

管理进 git 的草稿台账 `data/wechat/drafts/<账号别名>/<合集>-<系列>.json`
（设计见 `design/微信公众号草稿台账设计.md`）。纯标准库、不调微信接口、
不提供任何删除远端草稿的命令：

```bash
python3 tools/wechat-ledger.py check                                # 全库校验（同 CI 守卫）
python3 tools/wechat-ledger.py list [--account <别名>] [--status pending]
python3 tools/wechat-ledger.py show --account <别名> <母稿路径>
python3 tools/wechat-ledger.py claim --account <别名> <母稿路径> --media-id <id>
python3 tools/wechat-ledger.py relocate --map data/migration/migration-moves.json
python3 tools/wechat-ledger.py forget --account <别名> <母稿路径>
python3 tools/wechat-ledger.py reconcile --account <别名> --remote-json snapshot.json [--apply]
```

写台账操作（`claim` / `relocate` / `forget` / `reconcile --apply`）落盘后默认用
`git commit --only` 自动提交本轮改动到的台账文件，绝不夹带工作区或暂存区里其它
改动，也不自动 `git push`（加 `--no-commit` 可关闭自动提交）。

## 4. 服务器运维（rsync 到服务器跑）

线上不是 Pages，是 rsync 到自建服务器，nginx 配套的三个脚本归这。
两个 shell 脚本都要 **root**、在服务器上跑，幂等（重跑只补缺的规则，先备份、
`nginx -t` 校验再 reload）。

| 脚本 | 在哪跑 | 干什么 |
| --- | --- | --- |
| `fix-soft-404.sh` | 服务器 | 把软 404（SPA fallback 导致未知路径回 200 首页）改成真 404 |
| `nginx_soft404.py` | 本地或服务器 | 同一件事的 Python 版：`--check` 只查、`--dry-run` 打 diff、默认打补丁 |
| `update-nginx-cache.sh` | 服务器 | 缓存 + CSP / Brotli 加固写入 `/etc/nginx/conf.d/blog.conf` |

`nginx_soft404.py` 接受一个 nginx 站点配置路径；`tests/test_soft_404.py`、
`tests/test_asset_cache_busting.py` 分别钉着这三个脚本的行为。
