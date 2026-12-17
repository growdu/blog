"""出包：把一期变成一个「照着做就能发完」的目录。

**出包前有三道闸。** 文案层（`pyv.epmeta.check_meta`）、技术层
（`pyv.preflight.check_video`）与抖音专属层（`douyin.contract`）各出一份 finding：

- `error` 级别 → **报错并停止**。不静默出包——发不出去的包出了也是白出，
  问题会被推到人工点发布那一步才爆出来。
- `warning` 级别 → **告警但继续**，并且写进 `publish.md` 清单，
  让出包的人看得见。

抖音专属那两道闸为什么不能并进前两层：

- **拼装后的 `text` 总长**：`pyv.epmeta` 逐字段查，查不出「三段加起来超了」。
- **站外引流**：`pyv.epmeta` 不知道抖音禁这个。这是平台规则，不是元数据格式。

判定只有 `pyv` 那一份，adapter 不自己判技术门槛：两个地方各判一次会出现
两个结论，门槛数字也会漂（规格 §6.1.3）。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from pyv import epmeta, lineage, preflight, sources

from douyin import assets, contract, snapshot, state

# 仓库根：douyin/douyin/package.py → douyin/douyin → douyin → video → 仓库根
REPO_ROOT = Path(__file__).resolve().parents[3]
# video/ 根：分层树（artifacts/work）与派生包目录都从这里起算。
VIDEO_ROOT = REPO_ROOT / "video"

# 清单里随状态改写的两处：抬头与状态说明。
#
# **状态一变，这两处就得跟着变。** 人只看 `publish.md`——
# 它写着「待你上传」而 `meta.json` 写着「已存草稿」，人就会**再传一遍**，
# 在平台上多出一条重复的作品。含糊地说状态是发布场景里最贵的一种 bug。
_STATUS_NOTE_START = "<!-- status-note:start -->"
_STATUS_NOTE_END = "<!-- status-note:end -->"

# 状态 → 清单抬头的说法
_STATUS_LABELS = {
    "packaged": "待发布",
    "drafted": "已存草稿，待发表",
    "published": "已发布",
}


def _status_heading(status: str, title: str, episode: str) -> str:
    label = _STATUS_LABELS.get(status, "待发布")
    return f"# {label}：{title}（{episode}）"


def _status_note(status: str) -> list[str]:
    """清单末尾的状态说明。措辞跟 `notify` 那一套对齐。"""
    if status == "drafted":
        return [
            "> **已存草稿，待你点发表。** 草稿已经在抖音后台了——"
            "**这不是「待上传」**，再传一遍会在平台上多出一条重复的作品。",
        ]
    if status == "published":
        return [
            "> **已发布。** 这一条已经发出去了。",
        ]
    return [
        "> **待你上传。** 这一步没做完之前，状态只能写「待上传」；"
        "存完草稿再回填成「已存草稿」。",
    ]


def rewrite_status_block(path: Path, status: str) -> None:
    """把清单里随状态改写的两处改成当前状态。

    `mark published` / `mark drafted` 改了 `meta.json`，清单也得跟着改——
    否则包里的 `publish.md` 与 `meta.json` 说的不是一回事。
    """
    if not path.is_file():
        return
    lines = path.read_text(encoding="utf-8").splitlines()
    for index, line in enumerate(lines):
        if line.startswith("# ") and "：" in line:
            # 只换抬头上的状态词，标题与期号原样留着。
            lines[index] = f"# {_STATUS_LABELS.get(status, '待发布')}：" + \
                line.split("：", 1)[1]
            break
    if _STATUS_NOTE_START in lines and _STATUS_NOTE_END in lines:
        start = lines.index(_STATUS_NOTE_START)
        end = lines.index(_STATUS_NOTE_END)
        lines[start + 1:end] = _status_note(status)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def repo_relative(path: str | Path, root: str | Path | None = None) -> str:
    """把路径写成相对仓库根的形式（**分隔符一律用 `/`**）。

    快照要入库。绝对路径换台机器就对不上，还把本机信息带进了库。

    两条规矩：

    1. **分隔符用正斜杠。** 快照是入库的文本，同一个仓库在 Windows 与
       Linux 上跑出来的内容必须一模一样——反斜杠会让每台机器各写一份，
       提交上去就成了「谁最后跑谁说了算」。
    2. **永远不是绝对路径。** 目标不在仓库里（甚至在另一个盘）时，
       `os.path.relpath` 拿不到相对路径；那就退回到目标所在盘根的相对形式，
       仍然不带盘符与绝对路径。
    """
    base = Path(root) if root else REPO_ROOT
    target = Path(path).resolve()
    try:
        relative = os.path.relpath(target, base.resolve())
    except ValueError:
        # Windows 跨盘符：两边没有共同祖先，relpath 直接抛。
        # 退回到目标所在盘的盘根——仍是相对路径，也不带本机盘符。
        relative = os.path.relpath(target, target.anchor)
    return Path(relative).as_posix()


class PackageError(RuntimeError):
    """出不了包：有硬约束违规（预检里 error 级别的 finding）。"""

    def __init__(self, findings):
        self.findings = list(findings)
        detail = "；".join(str(f) for f in self.findings)
        super().__init__(f"预检未通过（{len(self.findings)} 条）：{detail}")



DEFAULT_OUT = Path(__file__).resolve().parents[1] / "out"
#: 本平台的包在分层树里的段名。
PLATFORM = "douyin"


def resolve_package_dir(episode: str, out_root: str | Path | None = None,
                        source: sources.EpisodeSource | None = None,
                        ) -> tuple[Path, Path]:
    """这一期的包目录与状态文件路径。

    - ``out_root`` 显式给了 → 老语义：包落 ``<out_root>/<期号>/``，
      状态在 ``<out_root>/state.json``（幂等台账随根走）；
    - 没给 → 按登记表派生分层目录
      ``video/artifacts/<合集>/<系列>/<期>/packages/douyin``，
      状态文件放包目录里（一期一目录，一切都在里面）。
      没登记就回退扁平 ``DEFAULT_OUT/<期号>/``——「不猜来源」的老规矩
      同样适用于产物路径。
    """
    if out_root is not None:
        root = Path(out_root)
        return root / episode, root / "state.json"
    rel = sources.package_rel_dir(episode, PLATFORM) if source is None \
        else _rel_dir_from(source, episode, PLATFORM)
    if rel:
        package_dir = VIDEO_ROOT.parent / rel
        return package_dir, package_dir / "state.json"
    return DEFAULT_OUT / episode, DEFAULT_OUT / "state.json"


def _rel_dir_from(source: sources.EpisodeSource, episode: str,
                  platform: str) -> str:
    rel = lineage.collection_series_dir(source.resolved)
    if not rel:
        return ""
    return f"{lineage.ARTIFACTS_ROOT}/{rel}/{episode}/packages/{platform}"


@dataclass
class PackageResult:
    """一次出包的结果。"""

    episode: str
    dir: Path
    files: dict[str, Path] = field(default_factory=dict)
    video_sha256: str = ""
    status: str = "packaged"
    reason: str = ""
    reused: bool = False
    warnings: list[str] = field(default_factory=list)


def _aspect_label(info: preflight.VideoInfo) -> str:
    """画幅标签——**按成片的实际尺寸算**，不写死。

    写死「竖版 9:16」的话，`--video` 指向横版成片时清单会自相矛盾
    （同一行里写着「1920×1080，竖版 9:16」）。而这份清单正是人照着
    去发布的那份说明：它写错了，人就把错的东西发出去了。

    「无品牌」**不写在这一栏**：adapter 验不出成片里有没有品牌字标与
    站外域名，写死等于替素材打包票。它写成下面的要求。
    """
    if info.height > info.width:
        return f"竖版 {info.width}×{info.height}"
    return f"横版 {info.width}×{info.height}"


def _checklist(episode: str, copy: contract.DouyinCopy,
               info: preflight.VideoInfo, text: str,
               warnings: list[str], limits: dict,
               status: str = "packaged",
               src: sources.EpisodeSource | None = None) -> str:
    topics = contract.topics_line(copy.topics)
    web_title, web_description = contract.web_fields(copy)
    # **上限写能力声明里的那个数**，不写死 1000：写死的话，改了
    # `video/capabilities/douyin.toml` 的 text_chars，清单还在说 1000——
    # 两处数字打架，人照着清单发，文案却被闸门拦下。
    limit = limits.get("text_chars")
    limit_text = f"，上限 {limit}" if isinstance(limit, int) and limit > 0 else ""
    title_limit = limits.get("title_chars")
    title_limit_text = (
        f"，上限 {title_limit}"
        if isinstance(title_limit, int) and title_limit > 0 else "")
    description_limit = limits.get("description_chars")
    description_limit_text = (
        f"，编辑上限 {description_limit}"
        if isinstance(description_limit, int) and description_limit > 0 else "")
    lines = [
        _status_heading(status, copy.title, episode),
        "",
        "| 项 | 值 |",
        "| --- | --- |",
        f"| 视频 | `video.mp4`（{info.duration:.1f} s，**{_aspect_label(info)}**） |",
        f"| 作品标题 | {copy.title}（{len(web_title)} 字{title_limit_text}） |",
        f"| 作品描述 | {len(web_description)} 字{description_limit_text} |",
        f"| 话题 | {topics or '（无）'} |",
        f"| 整段文案（开放平台 api 档用） | {len(text)} 字{limit_text} |",
        "| 封面 | 竖封面槽位 `cover_3x4.jpg`；横封面槽位 `cover_4x3.jpg` |",
    ]
    # 知识来源：合集 → 系列（第 N/M 章）→ 文章，含上一期/下一期。
    # 与视频号/B 站同一份共享逻辑（pyv.sources）；抖音简介**不附**链接
    # （平台禁站外引流），来源只落在清单与 meta.json 这两个本地产物里。
    for name, value in sources.source_rows(src):
        lines.append(f"| {name} | {value} |")
    lines += [
        "",
        "## 步骤（创作者中心 → 作品发布 → 发布视频）",
        "",
        "- [ ] 上传 `video.mp4`",
        "- [ ] 「作品标题」填 `title.txt` 的内容"
        f"（**只填这一行**，{len(web_title)} 字{title_limit_text}）",
        "- [ ] 「作品描述」填 `description.txt` 的内容，再换一行，"
        "填 `topics.txt` 的内容",
        "- [ ] 封面：**两个槽位要分别上传两张图**——"
        "封面弹窗顶部有「设置竖封面 / 设置横封面」两个页签，"
        "竖封面槽位传 `cover_3x4.jpg`，横封面槽位传 `cover_4x3.jpg`"
        "（只传一张，后台的「发文助手」会提示「横/竖双封面缺失」；"
        "两张都传了会变成「封面效果检测通过」）",
        "- [ ] **点「暂存离开」存草稿**——旁边那个「发布」是直接发表，别点错",
        "- [ ] 存完**回上传页或首页确认入口还在**："
        "上传页会弹「你还有上次未发布的视频，是否继续编辑？」，"
        "首页的作品发布卡片上会出现「继续编辑」"
        "（辅助提示是「你有一个上次未发布的作品」）；"
        "点进去看到本条的标题与描述，才算存成功",
        "- [ ] 回填状态：`python -m douyin.cli mark drafted "
        f"{episode}`",
        "- [ ] 真要发表时：从「继续编辑」进去点「发布」，"
        f"再回填 `python -m douyin.cli mark published {episode} --url \"<链接>\"`",
        "",
        "> **抖音的草稿不在「内容管理」里。** 2026-11-15 实测："
        "内容管理 → 作品的筛选只有「全部 / 已发布 / 审核中 / 未通过」，"
        "**没有草稿一栏**；上传页（`content/upload`）也没有草稿列表——"
        "它只有一条「你还有上次未发布的视频，是否继续编辑？」的提示。",
        "",
        "> **草稿有两个入口，都要走平台自己给的按钮。** 2026-11-15 实测："
        "①上传页提示里的「继续编辑」（URL 带 `?enter_from=draft`），"
        "②首页 → 作品发布卡片 →「继续编辑」（URL 带 `?enter_from=home_draft`）。"
        "**别直接打开草稿编辑页的 URL**——实测直接开 `?enter_from=draft` "
        "得到的是**空编辑器**：标题与描述都是空的，视频也没了。",
        "",
        "> **草稿会消失，别当保险箱。** 2026-11-15 实测到一次："
        "中途首页的「继续编辑」入口消失了，"
        "直接开草稿编辑页 URL 是空的。存完草稿要当场确认入口还在。",
        "",
        "> **同时能留几条草稿没实测**，只验过一条。"
        "要发两条就先发完一条再存下一条。",
        "",
        "> **网页后台是标题与描述两个框。** 开放平台 API 那一个 `text` 字段"
        "（`text.txt`）是切 `api` 档时才用的——整段贴进描述框，"
        "标题会在正文里重复一遍。",
        "",
        "> **话题内嵌在描述里就行。** 描述框里写 `#话题` 会被抖音识别成"
        "真话题（实测：敲 `#开源` 立刻弹出热度与关联话题），"
        "不用点「#添加话题」。",
        "",
        "> **文案原样贴，别自己加东西。** 抖音禁站外引流与过度营销——"
        "在文案里加网址、微信号、QQ、电话，都是最常见的限流原因。"
        "要补充信息，发在评论区。",
        "",
        "> **成片要选无品牌导流版。** 画面里不能出现品牌字标与站外域名——"
        "带品牌片头片尾的那一版会被判「过度营销 + 站外引流」而限流"
        "（规格 §6.6.4）。这一条 adapter 验不出来（它看不见成片里的字），"
        "所以要你对着上面的画幅与成片自己确认。",
        "",
    ]
    if warnings:
        lines += ["## 预检告警", ""]
        lines += [f"- ⚠️ {warning}" for warning in warnings]
        lines += [""]
    lines += [
        _STATUS_NOTE_START,
        *_status_note(status),
        _STATUS_NOTE_END,
        "",
    ]
    return "\n".join(lines)


def _douyin_limits_loader(capabilities_dir: str | Path | None):
    """能力声明的读法。默认读仓库里那份 `video/capabilities/`。"""
    if capabilities_dir is None:
        return epmeta.load_limits
    base = Path(capabilities_dir)

    def load(platform: str) -> dict:
        return epmeta.load_limits(platform, base)

    return load


def _douyin_only(meta: epmeta.EpisodeMeta) -> epmeta.EpisodeMeta:
    """只留抖音那一段。

    `check_meta` 会把各平台都看一遍，但抖音的 adapter 只对抖音负责——
    「这一期没配 B站文案」不是抖音的发布问题，不该进抖音的清单。
    """
    return epmeta.EpisodeMeta(
        episode=meta.episode, title=meta.title, cover_at=meta.cover_at,
        url=meta.url, douyin=meta.douyin, path=meta.path)


def _for_douyin(findings: list) -> list:
    """只留抖音自己的 finding。"""
    kept = []
    for finding in findings:
        if (finding.rule_id == "epmeta.platform-missing"
                and "douyin" not in finding.message):
            continue
        kept.append(finding)
    return kept


def _douyin_rule_findings(text: str, limits: dict, episode: str) -> list:
    """抖音专属的两道闸。

    这两条是平台规则，`pyv.epmeta` 不知道——它管的是元数据的形状与各段上限，
    管不了「拼起来超了」与「文案里有站外引流」。
    """
    findings = []
    for message in contract.check_text_length(text, limits):
        findings.append(epmeta.Finding(
            "douyin.text-limit", epmeta.ERROR, message, episode))
    for message in contract.check_no_outbound(text):
        findings.append(epmeta.Finding(
            "douyin.outbound-link", epmeta.ERROR, message, episode))
    return findings


def _limits_or_empty(limits_loader, platform: str) -> dict:
    """读能力声明的 `[limits]`；读不到就当空。

    读不到时**已经**有 finding 报出来了（`check_meta` 里的 `epmeta.limits`），
    出包会被拦住。这里再抛一次异常只是把同一个问题报两遍——而且换个
    方式报（traceback 而不是 finding）。
    """
    try:
        return limits_loader(platform)
    except epmeta.MetaError:
        return {}


def preflight_findings(meta: epmeta.EpisodeMeta, info: preflight.VideoInfo,
                       episode: str,
                       capabilities_dir: str | Path | None = None,
                       limits: dict | None = None) -> list:
    """出包前的预检：文案层 + 技术层 + 抖音专属层。

    返回的 finding 里 `error` 的必须先改，`warning` 的要写进清单。
    """
    limits_loader = _douyin_limits_loader(capabilities_dir)
    findings = epmeta.check_meta(
        _douyin_only(meta),
        contract_episode=episode,
        duration=info.duration,
        limits_loader=limits_loader,
    )
    findings = _for_douyin(findings)
    findings.extend(preflight.check_video(info, "douyin", capabilities_dir))

    if limits is None:
        limits = _limits_or_empty(limits_loader, "douyin")
    copy = contract.slice_copy(meta)
    text = contract.build_text(copy)
    findings.extend(
        _douyin_rule_findings(text, limits, episode))
    return findings


def build_package(episode: str, meta: epmeta.EpisodeMeta, video: str | Path,
                  out_root: str | Path | None = None,
                  capabilities_dir: str | Path | None = None,
                  outbox_dir: str | Path | None = None) -> PackageResult:
    """出一期在抖音上的发布包。"""
    copy = contract.slice_copy(meta)
    text = contract.build_text(copy)
    video_path = Path(video)
    if not video_path.is_file():
        raise FileNotFoundError(f"成片不存在：{video_path}")

    info = preflight.probe(video_path)
    limits = _limits_or_empty(_douyin_limits_loader(capabilities_dir), "douyin")
    findings = preflight_findings(meta, info, episode, capabilities_dir, limits)
    errors = [f for f in findings if f.level == epmeta.ERROR]
    if errors:
        # 有硬约束违规就不出包——宁可现在报错，也不要出一个发不出去的包。
        raise PackageError(errors)
    warnings = [str(f) for f in findings if f.level != epmeta.ERROR]

    source = sources.load(episode)
    target, state_path = resolve_package_dir(episode, out_root, source)
    store = state.StateStore(state_path)
    previous = store.get(episode)
    digest = preflight.file_sha256(video_path)

    # 包里该有的东西。**清单、封面、软链一样都不能少**——少了就是
    # 一个发不出去的包，而命令会报「成功」。
    names = ("video.mp4", "cover.jpg", "cover_3x4.jpg", "cover_4x3.jpg",
             "title.txt", "description.txt", "topics.txt", "text.txt",
             "publish.md")
    files = {name: target / name for name in names}

    reused = False
    if previous.video_sha256 == digest and (target / "meta.json").is_file():
        # 成片没变：抽帧与软链复用，不重做费事的那部分。
        # **但要复查包里东西还在不在**：软链会悬空（成片被删了/换了），
        # 别的文件也会被人手删。少了任何一件就重出——复用不是
        # 「目录还在就算数」。
        missing = sorted(name for name, path in files.items()
                         if not path.exists())
        if not missing:
            reused = True
    if not reused:
        target.mkdir(parents=True, exist_ok=True)
        assets.make_covers(video_path, copy.cover_at, target)
        link = target / "video.mp4"
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to(video_path.resolve())
    else:
        # 封面重抽一次：包里那张是上一次抽的，而元数据里的取帧点可能改了。
        # 封面与 `meta.json` 记的 `cover_at` 对不上，人按清单选封面就会
        # 选错那一帧（清单说 1.0 秒，包里那张是 3 秒的）。
        assets.make_covers(video_path, copy.cover_at, target)

    # **文案每次都按当前元数据重写。**
    # 成片没变 ≠ 文案没变：改了标题再重跑，必须出新标题。
    # 否则包里的文案停在旧版本，而命令还报「成功」——那是静默成功。
    #
    # 抖音**不在简介里附落地链接**：平台禁站外引流（contract.check_no_outbound
    # 是文案闸），生成的链接只进清单与 `meta.json` 的 `source` 段——
    # 那两处是本地产物，不进平台。
    (target / "title.txt").write_text(copy.title, encoding="utf-8")
    (target / "description.txt").write_text(copy.description, encoding="utf-8")
    (target / "topics.txt").write_text(
        contract.topics_line(copy.topics), encoding="utf-8")
    # text.txt 是平台真正要的那一个字段：标题、正文、话题拼好的整段。
    (target / "text.txt").write_text(text, encoding="utf-8")

    # 人工回填的发布状态不能被出包抹掉。
    # 成片没变 → 之前发出去的就是这一条，状态保留；
    # 成片变了 → 发出去的是另一条片子，状态回到「待上传」。
    if reused:
        status = previous.status
        published_url = previous.published_url
    else:
        status = "packaged"
        published_url = None

    # 清单要按**当前状态**写：复用包的状态可能是「已存草稿」，
    # 清单还写「待你上传」，人会再传一遍。
    (target / "publish.md").write_text(
        _checklist(episode, copy, info, text, warnings, limits,
                   status=status, src=source),
        encoding="utf-8")

    (target / "meta.json").write_text(
        json.dumps({
            "episode": episode,
            "video_sha256": digest,
            "files": sorted(files),
            "cover_at": copy.cover_at,
            "text_chars": len(text),
            # 人工发布这一步没做完，状态就只能是「待上传」。
            "status": status,
            "published_url": published_url,
            "source": sources.source_payload(source),
        }, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )

    store.save(episode, state.DouyinState(
        episode=episode, video_sha256=digest, status=status,
        published_url=published_url,
    ))

    reason = {
        "packaged": "开放平台发布能力需企业主体，已出包待人工上传",
        "drafted": "已存草稿，待人工发表",
        "published": "人工发布后回填",
    }.get(status, "人工发布后回填")
    outbox = Path(outbox_dir) if outbox_dir else snapshot.OUTBOX_DIR
    snapshot.write_snapshot(
        outbox / f"{episode}__douyin.json",
        episode=episode, status=status, title=copy.title,
        package_dir=repo_relative(target), published_url=published_url,
        reason=reason,
    )
    return PackageResult(
        episode=episode, dir=target, files=files, video_sha256=digest,
        status=status, reason=reason, reused=reused, warnings=warnings,
    )


def mark_published(target: str | Path, url: str) -> Path:
    """回填发布链接：包里的机器可读快照也跟着更新。"""
    directory = Path(target)
    path = directory / "meta.json"
    if not path.is_file():
        raise FileNotFoundError(f"发布包不存在：{directory}")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["status"] = "published"
    data["published_url"] = url
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    rewrite_status_block(directory / "publish.md", "published")
    return path


def mark_drafted(target: str | Path) -> Path:
    """回填「已存草稿」：草稿已在抖音后台，等人点发表。

    **和 `published` 是两回事。** 草稿还没发出去，所以 `published_url` 要清掉——
    留着旧链接会让人以为这条已经发出去了。

    这一档是 **2026-11-15 实测出来的**：点「暂存离开」之后，平台首页的
    「作品发布」卡片上出现「继续编辑」，点进去 URL 带 `?enter_from=home_draft`，
    视频与文案都在原处。**不是**拍脑袋设的档位（规格 §6.6.1）。
    """
    directory = Path(target)
    path = directory / "meta.json"
    if not path.is_file():
        raise FileNotFoundError(f"发布包不存在：{directory}")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["status"] = "drafted"
    data["published_url"] = None
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    rewrite_status_block(directory / "publish.md", "drafted")
    return path
