"""发布包的写出层（设计 §8）：HTML 外壳、导读页、manifest、report、README。

写出纪律：**先写临时目录，全部成功后原子改名为目标目录**——失败时
不留下半成品发布包。manifest/report 里的列表一律按稳定规则排序，
生成时间只出现在独立字段，不参与任何内容摘要。
"""

from __future__ import annotations

import html as html_mod
import json
import os
import posixpath
import re
import shutil

_PHONE_WIDTH = 420

_SHELL_CSS = (
    "body{font-family:-apple-system,'PingFang SC','Hiragino Sans GB',"
    "'Microsoft YaHei',sans-serif;color:#24292f;background:#fff;"
    "line-height:1.75;}\n"
    f"main{{max-width:{_PHONE_WIDTH}px;margin:0 auto;padding:12px 16px 48px 16px;}}\n"
    "h1{font-size:20px;line-height:1.4;}\n"
    "code,pre{font-family:ui-monospace,Consolas,Menlo,monospace;}\n"
    "img{max-width:100%;}\n"
)


def html_document(title, body_html, banner=""):
    """完整 HTML 文档：本地手机宽度预览 + 浏览器全选复制即为导入正文。"""
    banner_html = f'<p style="{_BANNER_STYLE}">{html_mod.escape(banner)}</p>' if banner else ""
    return (
        "<!doctype html>\n"
        '<html lang="zh-CN">\n<head>\n<meta charset="utf-8"/>\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1"/>\n'
        f"<title>{html_mod.escape(title)}</title>\n"
        f"<style>{_SHELL_CSS}</style>\n</head>\n<body>\n<main>\n"
        f"{banner_html}"
        f"{body_html}\n</main>\n</body>\n</html>\n"
    )


_BANNER_STYLE = (
    "margin:0 0 16px 0;padding:8px 12px;background:#fff8e6;border:1px solid #d29922;"
    "color:#7d5c00;font-size:13px;"
)


def article_filename(spec):
    """包内文件名：`NN-<slug>.html`（导读为 index.html）。

    源文件名常自带 `01-` 这类序号，前面再拼系列序号会变成 `01-01-…`；
    拼 seq 时把源文件名自带的开头序号剥掉。
    """
    if spec.generated:
        return "index.html"
    stem = posixpath.basename(spec.source_rel or "article") if spec.source_rel else "article"
    stem = posixpath.splitext(stem)[0]
    stem = stem.strip().replace("/", "-") or "article"
    if spec.seq:
        stripped = re.sub(r"^[\d]+[\s._-]+", "", stem)
        return f"{spec.seq:02d}-{stripped or stem}.html"
    return f"{stem}.html"


def collection_index_html(collection, series_entries, article_entries_by_series):
    """合集导读：系列目标、推荐顺序、文章目录（设计 §5：不补造内容事实）。"""
    col = collection
    parts = [f'<h1 style="font-size:20px;">【{html_mod.escape(col.title)}】合集导读</h1>']
    if col.summary:
        parts.append(f'<p style="line-height:1.8;font-size:15px;">{html_mod.escape(col.summary)}</p>')
    if col.audience:
        parts.append("<blockquote style=\"" + _QUOTE + "\">适合谁读：" + html_mod.escape("；".join(col.audience)) + "</blockquote>")
    if col.prerequisites:
        parts.append("<blockquote style=\"" + _QUOTE + "\">先修：" + html_mod.escape("；".join(col.prerequisites)) + "</blockquote>")
    if col.outcomes:
        parts.append("<blockquote style=\"" + _QUOTE + "\">读完你会：" + html_mod.escape("；".join(col.outcomes)) + "</blockquote>")
    parts.append('<h2 style="font-size:18px;">系列与阅读顺序</h2>')
    parts.append("<ol>")
    for entry in series_entries:
        parts.append(
            f'<li style="margin:8px 0;"><strong>{html_mod.escape(entry["title"])}</strong>'
            + (f' — {html_mod.escape(entry["summary"])}' if entry.get("summary") else "")
            + "</li>"
        )
    parts.append("</ol>")
    parts.append('<h2 style="font-size:18px;">文章目录</h2>')
    for entry in series_entries:
        parts.append(f'<h3 style="font-size:16px;">{html_mod.escape(entry["title"])}</h3>')
        parts.append("<ol>")
        for art in article_entries_by_series.get(entry["series_id"], []):
            parts.append(
                f'<li style="margin:6px 0;">{html_mod.escape(art["title"])}'
                + (f'（本包内：<a href="{html_mod.escape(art["package_path"])}">本地预览</a>）'
                   if art.get("package_path") else "")
                + "</li>"
            )
        parts.append("</ol>")
    return "\n".join(parts)


def series_index_html(series, collection, articles):
    """系列导读：系列目标、文章目录、先修关系。"""
    parts = [
        f'<h1 style="font-size:20px;">【{html_mod.escape(collection.title)}·'
        f'{html_mod.escape(series.id)}】{html_mod.escape(series.title)}</h1>'
    ]
    if series.summary:
        parts.append(f'<p style="line-height:1.8;font-size:15px;">{html_mod.escape(series.summary)}</p>')
    if series.learning_goal and series.learning_goal != series.summary:
        parts.append("<blockquote style=\"" + _QUOTE + "\">学习目标：" + html_mod.escape(series.learning_goal) + "</blockquote>")
    parts.append('<h2 style="font-size:18px;">文章目录</h2>')
    parts.append("<ol>")
    for art in articles:
        parts.append(
            f'<li style="margin:6px 0;">{html_mod.escape(art["title"])}'
            + (f'（本包内：<a href="{html_mod.escape(art["package_path"])}">本地预览</a>）'
               if art.get("package_path") else "")
            + "</li>"
        )
    parts.append("</ol>")
    return "\n".join(parts)


_QUOTE = (
    "margin:16px 0;padding:12px 16px;border-left:4px solid #1a73e8;"
    "background:#f6f8fa;line-height:1.75;font-size:14px;"
)


def package_readme(entries, output_rel):
    """发布包使用说明（给编辑者）。"""
    lines = [
        "# 公众号发布包（机器生成，请勿手改正文事实）",
        "",
        f"本目录由 `tools/export-wechat.py` 生成（相对仓库：`{output_rel}`）。",
        "生成器只做格式与资源转换；**手机预览、字数复核、图片上传、最终发布**由编辑者在公众号后台完成。",
        "",
        "## 使用步骤",
        "",
        "1. 在浏览器打开对应文章 HTML（页面按手机宽度渲染）。",
        "2. 全选页面正文，复制粘贴进公众号编辑器；标题、摘要按 manifest 里的 `title` / `lead` 填。",
        "3. 图片：粘贴后如未自动上传，按 manifest 的 `assets` 清单把 `assets/` 下的文件逐张上传替换。",
        "4. 对照 report.json 里逐条处理 `error` / `warning`（每条都给了文件与行号和建议动作）。",
        "5. 发布前按方案验收清单逐项检查：图片加载、链接可点、无 Markdown/HTML 残留、表格不挤压。",
        "",
        "## 本包文章",
        "",
        "| 拟用标题 | 源文件 | 包内文件 | 状态 |",
        "| --- | --- | --- | --- |",
    ]
    for e in entries:
        status = "草稿（未 published）" if e.get("draft") else "正式"
        if e.get("needs_human"):
            status += "；有待人工处理项"
        lines.append(f"| {e['title']} | `{e['source']}` | `{e['path']}` | {status} |")
    lines += [
        "",
        "## 提醒",
        "",
        "- 外链图片与外链文本需要人工确认可达性与版权（report 里逐条列了）。",
        "- 编辑器内的**技术性**改动必须回写 `docs/` 母稿并重新导出，不要只改发布稿。",
        "",
    ]
    return "\n".join(lines)


def write_package_tree(output_dir_abs, tmp_dir, manifest, report, readme_text, pages):
    """原子写出：往调用方建好的临时目录里补齐文本产物 → 改名为目标目录。

    tmp_dir 由调用方在转换前建好——二进制资源在转换阶段就已经由
    AssetStore 拷进这个目录了，这里再补 pages/manifest/report/README，
    最后一次 rename 落地。任一步失败都删临时目录，不留半成品发布包。
    """
    try:
        for rel, content in pages.items():
            dest = os.path.join(tmp_dir, *rel.split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "w", encoding="utf-8") as fh:
                fh.write(content)
        with open(os.path.join(tmp_dir, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        with open(os.path.join(tmp_dir, "report.json"), "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        with open(os.path.join(tmp_dir, "README.md"), "w", encoding="utf-8") as fh:
            fh.write(readme_text)
        if os.path.exists(output_dir_abs):
            shutil.rmtree(output_dir_abs)
        os.rename(tmp_dir, output_dir_abs)
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    return output_dir_abs


__all__ = [
    "html_document",
    "article_filename",
    "collection_index_html",
    "series_index_html",
    "package_readme",
    "write_package_tree",
]
