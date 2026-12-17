#!/usr/bin/env python3
"""build-vip.py —— 精华系列静态页直出（/vip/）。

M1 范围：落地页 + 锁定阅读页，正文**明文占位**（加密与解锁在 M2/M3
接入——设计正本 ``design/精华系列与付费解锁设计.md``）。

数据源是**私有仓**在本机的检出 ``./vip``（公开仓把它 gitignore，母稿
绝不进公开仓）。目录不存在就**显式失败**：一次部署悄悄丢掉整个精华
区，比构建红严重得多（不静默成功）。

产物（确定性输出：同输入同字节，跑两次 diff 为空——守卫钉住）：

  public/vip/index.html                      落地页（橱窗：标题+摘要）
  public/vip/read/<目录>/<slug>/index.html   阅读页（M1 明文，noindex）

边界（每条有守卫 tests/test_vip.py 与影子链守卫钉着）：

- ``vip/`` 不进公开仓的 git、不进搜索索引、不进台账/学习路径；
- 精华页不挂主题模板——极简独立版式，只带返回落地页/主站的链接。
"""

import argparse
import html
import os
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import docsource  # noqa: E402  noqa 后随 sync-hexo 的同款导入方式

try:
    import mistune  # noqa: E402
except ImportError:
    # CI 与新环境最容易撞上：mistune 在 requirements/dev.txt，但 build 作业
    # 不装 dev.txt。报错要说清装法，别让人对着 ModuleNotFoundError 猜。
    print("错误：缺 mistune（markdown 渲染）。装法：python3 -m pip install "
          "mistune，或 pip install -r requirements/dev.txt；CI 侧的安装写在 "
          "hexo.yml 的 Build vip pages 步骤里。")
    sys.exit(2)

try:
    import yaml  # noqa: E402
except ImportError:
    print("错误：缺 pyyaml（front matter 解析）。装法：python3 -m pip install pyyaml。")
    sys.exit(2)

# 极简阅读版式：不依赖主题，自带全部样式。配色取站内正文的观感
# （米白底、深灰正文、等宽代码块），别加任何动画/装饰。
_CSS = """\
body{margin:0;background:#f5f2ea;color:#333;font-family:-apple-system,'PingFang SC',\
'Hiragino Sans GB','Microsoft YaHei',sans-serif;line-height:1.75}
.wrap{max-width:820px;margin:0 auto;padding:24px 20px 64px}
a{color:#0d6d6d;text-decoration:none}a:hover{text-decoration:underline}
.crumb{font-size:13px;color:#8a8a80;margin-bottom:8px}
h1{font-size:1.7rem;margin:18px 0 6px;line-height:1.4}
h2{font-size:1.3rem;margin:30px 0 10px}
.desc{color:#666f66;font-size:.95rem;margin:0 0 18px}
.notice{border:1px solid #d8c89a;background:#fbf4dd;color:#7a6520;border-radius:6px;\
padding:10px 14px;font-size:.88rem;margin:0 0 22px}
.group{margin-top:34px}.group h2{font-size:1.15rem;border-bottom:1px solid #ddd8c8;\
padding-bottom:6px}
.item{margin:14px 0}.item a{font-size:1.02rem;font-weight:600}
.item .d{color:#666f66;font-size:.9rem;margin-top:2px}
pre{background:#2d333b;color:#cdd9e5;padding:12px 14px;border-radius:6px;\
overflow:auto;font-size:.86rem;line-height:1.5}
code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
p>code,li>code{background:#ece7d8;padding:1px 5px;border-radius:3px;font-size:.9em}
table{border-collapse:collapse;margin:14px 0;font-size:.92rem}
th,td{border:1px solid #d5d0c0;padding:6px 10px}th{background:#ece7d8}
blockquote{margin:14px 0;padding:2px 14px;border-left:3px solid #c9c2ae;color:#5c625c}
"""

_M1_NOTICE = (
    "M1 占位：正文当前是明文直出（链路验证期），加密与解锁在 M2/M3 接入。"
)


def _e(text):
    """HTML 转义（标题/摘要来自自己的仓库，转义只为防手滑字符）。"""
    return html.escape(str(text), quote=False)


def parse_article(path):
    """读一篇母稿：front matter（yaml）+ 正文（mistune 渲染）。

    标题取法与全站同源（fm title > 正文 H1 > 目录名，docsource 的解析
    处理过转义引号，别在别的工具里再造一份）。
    """
    text = path.read_text(encoding="utf-8")
    fm_text, body = docsource.split_fm(text)
    fm = {}
    if fm_text:
        try:
            fm = yaml.safe_load(fm_text) or {}
        except yaml.YAMLError as exc:
            raise SystemExit("错误：{} 的 front matter 解析失败：{}".format(path, exc))
    title = fm.get("title") or docsource.extract_title(body) \
        or docsource.fallback_title(path)
    description = str(fm.get("description") or "").strip()
    tldr = str(fm.get("tldr") or "").strip()
    body_html = mistune.html(body)
    return {"fm": fm, "title": title, "description": description,
            "tldr": tldr, "body": body, "body_html": body_html}


def collect(vip_dir):
    """收集全部精华文章：``<顶层目录>/<slug>/index.md``，排序确定。

    顶层目录是「合集-系列」段，slug 是文章段——两层就是 URL 的两段
    （/vip/read/<顶层>/<slug>/）。隐藏目录（.git 等）与 ``_index.md``
    不算文章。
    """
    articles = []
    for entry in sorted(p for p in vip_dir.iterdir() if p.is_dir()
                        and not p.name.startswith(".")):
        for slug_dir in sorted(p for p in entry.iterdir() if p.is_dir()
                               and not p.name.startswith(".")):
            index = slug_dir / "index.md"
            if not index.is_file():
                continue
            art = parse_article(index)
            art["group"] = entry.name
            art["slug"] = slug_dir.name
            art["url"] = "read/{}/{}/".format(entry.name, slug_dir.name)
            articles.append(art)
    return articles


def _page(title, description, body, *, noindex, crumb):
    head = "<meta charset=\"utf-8\">" \
           "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
    if noindex:
        head += "<meta name=\"robots\" content=\"noindex\">"
    crumb_html = "<div class=\"crumb\">{}</div>".format(crumb) if crumb else ""
    return ("<!DOCTYPE html><html lang=\"zh-CN\"><head>{head}"
            "<title>{t}</title>{d}<style>{css}</style></head><body>"
            "<div class=\"wrap\">{crumb}{body}</div></body></html>").format(
        head=head, t=_e(title),
        d=("<meta name=\"description\" content=\"{}\">".format(_e(description))
           if description else ""),
        css=_CSS, crumb=crumb_html, body=body)


def render_landing(articles, index_doc):
    intro_html = mistune.html(index_doc["body"]) if index_doc else ""
    groups = {}
    for art in articles:
        groups.setdefault(art["group"], []).append(art)
    parts = ["<h1>{}</h1>".format(_e(index_doc["title"] if index_doc else "精华系列"))]
    if index_doc and index_doc["description"]:
        parts.append("<p class=\"desc\">{}</p>".format(_e(index_doc["description"])))
    parts.append(intro_html)
    for group in sorted(groups):
        parts.append("<div class=\"group\"><h2>{}</h2>".format(_e(group)))
        for art in groups[group]:
            parts.append(
                "<div class=\"item\"><a href=\"{url}\">{t}</a>"
                "<div class=\"d\">{d}</div></div>".format(
                    url=art["url"], t=_e(art["title"]),
                    d=_e(art["description"] or art["tldr"])))
        parts.append("</div>")
    crumb = "<a href=\"/\">← 返回主站</a>"
    return _page("精华系列", index_doc["description"] if index_doc else "",
                 "".join(parts), noindex=False, crumb=crumb)


def render_locked(art):
    body = ("<div class=\"notice\">{}</div>"
            "<h1>{}</h1>"
            "<p class=\"desc\">{}</p>"
            "{}").format(_M1_NOTICE, _e(art["title"]), _e(art["description"]),
                         art["body_html"])
    crumb = "<a href=\"/vip/\">← 返回精华系列</a> · <a href=\"/\">返回主站</a>"
    return _page(art["title"], art["description"], body,
                 noindex=True, crumb=crumb)


def main(argv=None):
    ap = argparse.ArgumentParser(description="直出 /vip/ 静态页（M1：明文占位）")
    ap.add_argument("--vip-dir", default="vip", help="私有仓检出目录（默认 vip）")
    ap.add_argument("--out", default="public/vip", help="产物目录（默认 public/vip）")
    args = ap.parse_args(argv)

    vip_dir = Path(args.vip_dir)
    if not vip_dir.is_dir():
        print("错误：找不到 {} —— 私有仓没检出在本机（git clone "
              "git@github.com:growduai/vip.git ./vip）。不静默跳过：一次部署"
              "悄悄丢掉整个精华区比构建红严重得多。".format(vip_dir))
        return 2
    out = Path(args.out)

    index_doc = None
    index_path = vip_dir / "_index.md"
    if index_path.is_file():
        index_doc = parse_article(index_path)

    articles = collect(vip_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text(render_landing(articles, index_doc),
                                    encoding="utf-8")
    n_pages = 1
    for art in articles:
        page_dir = out / "read" / art["group"] / art["slug"]
        page_dir.mkdir(parents=True, exist_ok=True)
        (page_dir / "index.html").write_text(render_locked(art), encoding="utf-8")
        n_pages += 1
    print("精华页直出：{}（落地页 1 + 文章页 {}）→ {}".format(
        len(articles), n_pages - 1, out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
