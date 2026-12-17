# 视频产物目录规划：产出物、中间产物与归档

**状态**：已拍板（2026-12-17），代码侧已适配；生产机（aiv 渲染线所在机器）的物理搬移在重启出片时执行。
**上位依据**：知识体系的三级词汇——**合集 → 系列 → 期**（`data/knowledge/` + `video/media/assets.json`）。产物目录与它同构，让「这一期的一切」聚在一个目录里：找得到、删得掉、归档得掉。

## 一、三种东西，三种待遇

| 类别 | 是什么 | 待遇 |
| --- | --- | --- |
| **产出物** | 成片变体（横版带品牌 / 竖版无品牌）——发布过的事实 | `video/artifacts/` 分层树，长期保存 |
| **中间产物** | storyboard 时间轴、渲染片段 build/、抽帧、TTS 留底——随时可清空重算 | `video/work/` 分层树，整树可删 |
| **发布包** | `video/<平台>/out/<期>/`（文案/清单/meta/封面/成片软链）——**可重算的半成品** | 维持现状不动（文案每次按元数据重写；包丢了重出一遍即可） |

发布包为什么不算产出物：它的每个文件都能从元数据 + 成片重算出来，删了不损失任何事实；把它收进分层树的收益低于改动出包/回填/幂等与 automation 包发现机制的成本。未来若要收拢（`artifacts/<合集>/<系列>/<期>/packages/<平台>/`），见 §六。

## 二、目录树

```
video/
  artifacts/                          # 产出物树（gitignore）
    postgresql/                       #   合集 id
      L05/                            #   系列 id（母稿所在系列）
        row-lock/                     #   期 = asset_id
          master-horizontal.mp4       #   成片变体——文件名 = 登记表 variant 名
          vertical-no-brand.mp4
  work/                               # 中间产物树（gitignore，可整树清空重算）
    postgresql/
      L05/
        row-lock/
          storyboard_row-lock.json            # 横版时间轴
          storyboard_row-lock__nobrand.json   # 无品牌
          storyboard_row-lock__vertical.json  # 竖版（对齐态另存 __vertical_aligned.json）
          build/                              # 渲染中间态（片段/brand//concat.txt/
                                              #   silent.mp4/subtitles.ass/_bgm_ducked.wav）
          narration.spoken.txt                # TTS 多音字替换留底
          frames/                             # 抽帧（frames.md 清单仍入库）
  archive/                            # 旧批次归档（gitignore，封存不再变动）
    2026-first-batch/
      out/  build/  storyboard_*.json  packages…   # 旧扁平结构原样封存
  channels/out/<期>/                   # 发布包：现状保持（平台内暂扁平）
  bilibili/out/<期>/
  douyin/out/<期>/
```

三条纪律：

1. **期目录名 = asset_id**（登记表里的稳定 id，不是文章 slug、不是平台期号）。
2. **成片文件名 = 登记表的 variant 名**（`master-horizontal.mp4` / `vertical-no-brand.mp4`）——登记什么名，盘上就叫什么名，名实一致。
3. **合集与系列由母稿派生**：第一条 document 引用所在文章的合集与系列，与落地链接、标题模板同一条规则。代码里只有一个派生点：`video/pyv/lineage.py` 的 `artifact_dir()` / `work_dir()` / `artifact_file()`。

## 三、与 aiv 渲染线（生产机 master_aiv）的落点对照

aiv 线代码零改动不可行——`Makefile` 的常量要跟着换（渲染引擎仍留在 master_aiv 分支）。生产机改 Makefile 时按此表落位（`<CID>/<SID>/<EP>` 由当期登记表决定）：

| Makefile 常量（现值） | 新值 |
| --- | --- |
| `OUT := ../out/$(EP).mp4` | `<repo>/video/artifacts/<CID>/<SID>/<EP>/master-horizontal.mp4` |
| `NOBRAND_OUT := ../out/$(EP)__nobrand.mp4` | `…/<EP>/master-horizontal-nobrand.mp4`（变体名进登记表后用之；未登记前保持旧名并存于同目录） |
| `VERTICAL_OUT := ../out/$(EP)__vertical.mp4` | `…/<EP>/vertical-no-brand.mp4` |
| `STORYBOARD/NOBRAND_STORYBOARD/VERTICAL_*` | `<repo>/video/work/<CID>/<SID>/<EP>/storyboard_…` |
| `BUILD/NOBRAND_BUILD/VERTICAL_BUILD := ../build/…` | `<repo>/video/work/<CID>/<SID>/<EP>/build/` |
| `review frames` 的 `FRAMES_DIR` | `<repo>/video/work/<CID>/<SID>/<EP>/frames/`（frames.md 清单仍入库 `aiv/review/`） |
| `narration_*.mp3`（白名单入库） | 维持 `aiv/` 原位——它是**出片必需输入**，不是中间产物 |

新登记一期时，`media_outputs[].path` 直接登记 `video/artifacts/<CID>/<SID>/<EP>/<variant>.mp4`——守门脚本按同一规则派生比对，登错就红。

## 四、旧六期的归档（生产机操作）

首批六期（pg-parallel-decode / csn-total-ordering / wal-interleave / parallel-apply / structured-ddl / row-lock）已发布完毕，产物**整体封存**，不再变动：

```bash
# 在生产机仓库根执行（成片与中间产物都是 gitignore 的本机产物）
mkdir -p video/archive/2026-first-batch
mv video/out video/archive/2026-first-batch/out
mv aiv/out aiv/build aiv/storyboard_*.json video/archive/2026-first-batch/   # 若 aiv 线同机
```

登记表（`video/media/assets.json`）六期的 `media_outputs` 已改指 `video/archive/2026-first-batch/out/<EP>.mp4`（含 `__vertical`）；守门脚本对 `video/archive/` 前缀**豁免分层比对**——封存的内容不追改，「落在 video/ 下」这道底线仍由 `pyv.lineage.check_asset` 守。

## 五、重启出片 checklist

1. `video/media/assets.json` 登记新期：`asset_id`、`source_refs`（第一条 document = 期号母稿）、`media_outputs`（路径按 §二派生：`video/artifacts/<合集>/<系列>/<期>/<variant>.mp4`）；
2. 母稿 front matter 补 `episode: <asset_id>`；
3. `video/publish/<asset_id>.json` 写发布元数据（标题按模板：`--suggest-titles` 看建议）；
4. 生产机按 §三改 Makefile（或用 `make EP=<id> …` 时传新落点），成片与中间产物落分层树；
5. 三个平台出包：`cd video/<平台> && python -m <pkg>.cli package <asset_id>`——默认成片路径自动按登记表派生；
6. `python3 video/tools/check-media-assets.py` 保持 exit 0。

## 六、发布包收拢（可选，暂不做）

若未来要把发布包也收进期目录（`artifacts/<合集>/<系列>/<期>/packages/<平台>/`），联动面：三包 `build_package` 的 `out_root` 语义、`state.json` 幂等台账落点、`mark/status` 的 `--out` 推导、`automation/browser/plan.py` 的包发现（改 rglob）、browser/cli.py 四个 `DEFAULT_*_PACKAGES`。收益是「一期一目录」的终极形态；成本是上述机制的成批改写。当前发布包维持平台内现状。
