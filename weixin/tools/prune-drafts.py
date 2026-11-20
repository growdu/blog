"""Clean the drafts that are too short or duplicated.

Run from the repository root::

    python3 weixin/tools/prune-drafts.py                    # 只出清单，不删
    python3 weixin/tools/prune-drafts.py --apply            # 真删
    python3 weixin/tools/prune-drafts.py --apply \
        --max-length 2000 --dup-rule article

The draft box is the end of the road for this pipeline -- the account
cannot publish through the API, so a human walks the box and presses
"publish" one draft at a time.  Drafts that are noise (a body that was
cut short, a second copy of an article that is already there) make
that walk longer for no gain, so they are worth throwing out.

Three things are decided here, and none of them touches the network
except the listing and the deletions:

``--max-length N``
    Every draft whose body is *shorter* than N characters goes.  The
    length is the one WeChat counts: the rendered HTML, tags and
    inline styles included.  Default 20000 -- the limit the pipeline
    works with, so a draft under it is one that was written before the
    limit changed.

``--min-length N``
    Every draft whose body is *at least* N characters goes.  This is
    the other reading of the same question: the platform's own field
    table says a body should be under 20000 characters, so the drafts
    over it are the ones that do not fit.

``--dup-rule``
    How two drafts are recognised as the same draft twice:
    ``title`` (same title), ``exact`` (same title and body),
    ``article`` (same article, ignoring the ``（一）`` part suffix --
    this one also drops the parts a newer split no longer has), or
    ``none``.

The default is a dry run: the plan is printed and written to
``weixin/out/prune-report.json``, and nothing is deleted until
``--apply`` says so.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "weixin"))

from wechat.prune import Draft, plan_prune  # noqa: E402
from wechat.publish import WeChatClient, WeChatError  # noqa: E402

BUCKETS = ("<2000", "2000-5000", "5000-10000", "10000-20000", ">20000")

# 微信在出口 IP 不在白名单里时回的错，消息里带着它看到的那个 IP。
IP_NOT_ALLOWED = 40164
_IP_IN_MESSAGE = re.compile(r"invalid ip ([\d.]+)")


def explain(error: Exception) -> str:
    """把微信的报错翻译成一句能动手的话。

    最常见的一条是「出口 IP 不在白名单里」——这机器走代理，
    ``curl ifconfig.me`` 看到的 IP 跟微信看到的不一样（见
    ``weixin/docs/03-试点记录.md``），所以只能拿微信报的那个来加白名单。
    """
    if getattr(error, "errcode", None) == IP_NOT_ALLOWED:
        match = _IP_IN_MESSAGE.search(getattr(error, "errmsg", "") or "")
        ip = match.group(1) if match else "（微信没说是哪个）"
        return ("出口 IP 不在公众号后台的 IP 白名单里。微信看到的 IP 是 {}，"
                "把它加进「设置与开发 → 基本配置 → IP 白名单」再跑一次。".format(ip))
    return str(error)


def length_bucket(length: int) -> str:
    """Which bucket a body length falls into."""
    if length < 2000:
        return BUCKETS[0]
    if length < 5000:
        return BUCKETS[1]
    if length < 10000:
        return BUCKETS[2]
    if length <= 20000:
        return BUCKETS[3]
    return BUCKETS[4]


def read_secrets(path: Path) -> dict:
    """Read the local credentials file, if there is one.

    The environment wins over the file, and a missing file is not an
    error -- the credentials may well be in the environment alone.
    """
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as error:
        raise SystemExit("凭据文件读不了: {}".format(error))
    return data if isinstance(data, dict) else {}


def fetch_drafts(client: WeChatClient) -> list:
    """Every draft in the box, with its body."""
    return [
        Draft(
            media_id=item.get("media_id", ""),
            title=item.get("title", ""),
            content=item.get("content", ""),
            update_time=item.get("update_time", 0) or 0,
        )
        for item in client.list_drafts(with_content=True)
    ]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="清理草稿箱里太短或重复的草稿")
    parser.add_argument("--apply", action="store_true",
                        help="真删（默认只出清单）")
    parser.add_argument("--max-length", type=int, default=20000,
                        help="正文短于此长度的草稿要删，默认 20000")
    parser.add_argument("--min-length", type=int, default=None,
                        help="正文不短于此长度的草稿要删，默认不启用")
    parser.add_argument("--part-only", action="store_true",
                        help="长度规则只管带「（一）」分片后缀的草稿，整篇不动")
    parser.add_argument("--keep-current-tail", action="store_true",
                        help="同一篇还有更长的分片时，不动它的短分片"
                             "（那是当前拆法的结尾，不是旧拆法的残留）")
    parser.add_argument("--dup-rule", default="title",
                        choices=["title", "exact", "article", "none"],
                        help="重复判据，默认 title（同标题）")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "weixin" / "out",
                        help="产物目录，默认 weixin/out")
    parser.add_argument("--secrets-file", type=Path,
                        default=ROOT / "weixin" / "secrets.json",
                        help="本地凭据 JSON，默认 weixin/secrets.json")
    parser.add_argument("--report", type=Path, default=None,
                        help="报告路径，默认 <out-dir>/prune-report.json")
    args = parser.parse_args(argv)

    secrets = read_secrets(args.secrets_file)
    appid = os.environ.get("WX_APPID") or secrets.get("appid", "")
    appsecret = os.environ.get("WX_APPSECRET") or secrets.get("appsecret", "")
    if not (appid and appsecret):
        print("缺少凭据：公众号的 AppID / AppSecret 在后台「设置与开发 → 基本配置」里，"
              "AppSecret 要点重置才能看到。", file=sys.stderr)
        print("拿到之后写进 {}（{{\"appid\": \"...\", \"appsecret\": \"...\"}}），"
              "或者设 WX_APPID / WX_APPSECRET。".format(args.secrets_file),
              file=sys.stderr)
        return 2

    client = WeChatClient(appid, appsecret)
    try:
        drafts = fetch_drafts(client)
    except WeChatError as error:
        print("读草稿箱失败：{}".format(explain(error)), file=sys.stderr)
        return 3
    if not drafts:
        print("草稿箱是空的，没什么可清理的")
        return 0

    plan = plan_prune(drafts, max_length=args.max_length or None,
                      min_length=args.min_length, dup_rule=args.dup_rule,
                      part_only=args.part_only,
                      keep_current_tail=args.keep_current_tail)

    buckets = {name: 0 for name in BUCKETS}
    for draft in drafts:
        buckets[length_bucket(draft.length)] += 1
    print("草稿箱 {} 篇，正文长度分布：".format(len(drafts)))
    for name in BUCKETS:
        print("  {:>12}: {} 篇".format(name, buckets[name]))
    print()
    print("判据：短于 {} 字符{}；重复按「{}」".format(
        args.max_length,
        "，不短于 {} 字符".format(args.min_length) if args.min_length is not None else "",
        args.dup_rule))
    if args.part_only:
        print("长度规则只管带分片后缀的草稿（整篇短文章不动）")
    if args.keep_current_tail:
        print("同一篇还有更长的分片时，它的短分片是当前拆法的结尾，保留")
    print("计划删除 {} 篇，保留 {} 篇".format(
        len(plan.candidates), len(plan.kept)))
    if drafts and len(plan.candidates) * 2 > len(drafts):
        print("⚠️  这一口径要删掉一半以上的草稿，先看一眼下面的清单再决定。")
    print()
    for draft, reason in plan.candidates:
        print("  - [{}] {} —— {}".format(
            draft.length, draft.title or "(无标题)", reason))
        print("      {}".format(draft.media_id))

    report_path = args.report or (args.out_dir / "prune-report.json")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "drafts_in_box": len(drafts),
        "rules": {
            "max_length": args.max_length,
            "min_length": args.min_length,
            "dup_rule": args.dup_rule,
            "part_only": args.part_only,
            "keep_current_tail": args.keep_current_tail,
        },
        "length_buckets": buckets,
        "candidates": [
            {"media_id": draft.media_id, "title": draft.title,
             "length": draft.length, "reason": reason}
            for draft, reason in plan.candidates
        ],
        "kept": [
            {"media_id": draft.media_id, "title": draft.title,
             "length": draft.length}
            for draft in plan.kept
        ],
        "applied": False,
        "deleted": [],
        "failed": [],
    }

    if not args.apply:
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8")
        print()
        print("这是预检，没有删任何东西。确认无误后加 --apply。")
        print("报告：{}".format(report_path))
        return 0

    failed = []
    total = len(plan.candidates)
    for index, (draft, reason) in enumerate(plan.candidates, 1):
        try:
            client.delete_draft(draft.media_id)
        except Exception as error:  # noqa: BLE001 - 一篇失败不该中断整轮
            failed.append({"media_id": draft.media_id, "title": draft.title,
                           "error": explain(error)})
            continue
        report["deleted"].append({"media_id": draft.media_id,
                                   "title": draft.title,
                                   "length": draft.length})
        if index % 50 == 0:
            print("  已处理 {}/{}".format(index, total))
    report["failed"] = failed
    report["applied"] = True
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8")

    print()
    print("已删除 {} 篇，失败 {} 篇。".format(
        len(report["deleted"]), len(failed)))
    for item in failed:
        print("  ! {} ({}): {}".format(
            item["title"] or "(无标题)", item["media_id"], item["error"]))
    print("报告：{}".format(report_path))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
