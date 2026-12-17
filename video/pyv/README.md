# pyv/ — 出包管线共享的只读模块

`channels/`、`bilibili/`、`douyin/` 都依赖这些模块；不装 wheel，由各包把 `video/` 挂上 `sys.path` 后 `from pyv import …`。

| 模块 | 管什么 |
| --- | --- |
| `epmeta` | 发布元数据的读法：`video/publish/<期号>.json` 的解析、平台文案限额（`video/capabilities/*.toml`） |
| `preflight` | 成片技术预检：ffmpeg 探测时长/分辨率/编码，对照能力声明的 `[media]` 门槛 |
| `lineage` | 来源溯源：读 `video/media/assets.json`，把 `source_refs` 解成带标题与 permalink 的实体并校验；系列内排位、前后期、系列锚点地址也在这里 |
| `sources` | 来源的呈现层（channels/bilibili 共用）：清单来源行、`meta.json` 的 `source` 段、简介落地链接、公众号同款标题模板 |

## 规矩

- adapter **只读**这里的模块，不修改；这里也只**读**两个数据文件（元数据、登记表），不互写。
- 三个模块只依赖标准库（preflight 另依赖 `pyv.epmeta`），所以不用装包。
- 这里只是 aiv 渲染流水线（在 `master_aiv` 分支）里被 adapter 依赖的**只读闭包**；渲染引擎、场景、合成等其余模块没有迁入本仓库。
