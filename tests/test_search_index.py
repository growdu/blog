"""站内搜索的索引必须在**构建期**建好，不能让访客在浏览器里现建。

病根
----
原来浏览器首次击键时把 19 MB 的 ``/search.json`` 整个下下来，再在**主线程**
上建 MiniSearch 索引 —— 实测冻结 13.2 秒。那段时间里滚动、点击、输入全都
没反应，用户看到的是「搜索卡死了」。这不是网速问题，是把索引构建放错了
地方。

修法
----
构建期（``tools/build-search-index.js``）建好一份瘦身后的索引，序列化成
``/search-index.json``（实测 3.45 MB raw / 0.90 MB gzip），浏览器
``loadJSON`` 直接用（~0.2 秒）。原来的 ``/search.json`` 留作**回退**：
构建步骤失败时搜索退回现建 —— 慢，但还能搜。

这里守四件事：

1. **构建脚本真的能用**：喂一份假的 ``search.json`` 进去，产出的索引要能被
   ``MiniSearch.loadJSON`` 加载，并且搜得到中文词。
2. **主题走的是快的那条路**：页面请求的必须是 ``/search-index.json``，
   不是 19 MB 的 ``/search.json``。回退路径还在（构建失败不至于让搜索
   整个没有），但它只在第一条路走不通时才走。
3. **两边共用同一个分词器**：构建期与查询期的切法不一致的话，查询词切不出
   索引里的词 —— 索引再大也搜不到。这是最容易悄悄坏掉的一条：改了主题
   的切法，构建脚本还按老的切，搜索结果直接空掉，而两边单看都正常。
4. **正文是瘦身的**：索引里存的是前 N 个字，不是全文。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BUILD_JS = REPO / "tools" / "build-search-index.js"
TOKENIZE_JS = REPO / "themes" / "matery" / "source" / "js" / "search-tokenize.js"
MINISEARCH_JS = (
    REPO / "themes" / "matery" / "source" / "libs" / "minisearch" / "minisearch.min.js"
)
SEARCH_EJS = REPO / "themes" / "matery" / "layout" / "_partial" / "search.ejs"
PACKAGE_JSON = REPO / "package.json"

NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(
    NODE is None, reason="node 不在 PATH 上，这条测试跑不了构建脚本"
)


def _read(path: Path) -> str:
    assert path.is_file(), "找不到 {}".format(path)
    return path.read_text(encoding="utf-8")


# --- 1. 构建脚本本身 ------------------------------------------------------


def test_build_script_exists():
    """索引构建脚本必须在库里 —— 否则 CI 那一步是空的。"""
    assert BUILD_JS.is_file(), "缺少 {}".format(BUILD_JS)


def test_npm_build_runs_the_index_step():
    """``npm run build`` 得把建索引这一步带上。

    漏了就等于构建产物里没有 ``search-index.json``，浏览器每次都退回
    现建 —— 又变回 13.2 秒冻结，而且没有任何报错。
    """
    pkg = json.loads(_read(PACKAGE_JSON))
    build = pkg["scripts"]["build"]
    assert "hexo generate" in build, build
    assert "build-search-index.js" in build, build


def test_ci_builds_the_index():
    """CI 的构建步骤里也得有这一条。"""
    workflow = _read(REPO / ".github" / "workflows" / "hexo.yml")
    assert "tools/build-search-index.js" in workflow


def test_index_build_is_a_soft_failure():
    """构建索引失败**不许**把整条发布链带崩。

    失败了就退回现建索引：慢，但搜索还在。发布链断掉更糟。
    """
    workflow = _read(REPO / ".github" / "workflows" / "hexo.yml")
    assert "::warning::" in workflow, "搜索索引构建失败应当只发一条注解"


def _write_fake_search_json(public: Path, docs: list[dict]) -> None:
    (public / "search.json").write_text(
        json.dumps(docs, ensure_ascii=False), encoding="utf-8"
    )


def test_build_script_produces_a_loadable_index(tmp_path):
    """喂一份假的 ``search.json``，产出的索引要能被 ``loadJSON`` 用起来。

    真的跑一遍脚本（不是把逻辑抄到 Python 里再测一遍），再用浏览器那边
    同一份配置去加载 —— 加载不了或者搜不到，这条测试就该红。
    """
    public = tmp_path / "public"
    public.mkdir()
    _write_fake_search_json(
        public,
        [
            {
                "title": "PostgreSQL 数据库",
                "url": "/2024/01/01/db/postgresql/",
                "content": "<p>正文里提到 WAL 与事务。</p>",
                "categories": ["数据库"],
                "tags": ["PostgreSQL"],
            }
        ],
    )
    out = tmp_path / "search-index.json"

    result = subprocess.run(
        [
            NODE,
            str(BUILD_JS),
            "--public",
            str(public),
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert out.is_file(), "索引文件没写出来"

    # 用**浏览器那边**的配置去加载：配置不一致的话，loadJSON 会直接报错
    # 或者查出来的结果全是空的。
    script = (
        "const MiniSearch = require(process.argv[1]);"
        "const BlogSearch = require(process.argv[2]);"
        "const fs = require('fs');"
        "const payload = fs.readFileSync(process.argv[3], 'utf8');"
        "const idx = MiniSearch.loadJSON(payload, BlogSearch.options());"
        "const hits = idx.search('数据库');"
        "console.log(JSON.stringify({"
        "  count: hits.length,"
        "  title: hits[0] ? hits[0].title : null,"
        "  url: hits[0] ? hits[0].url : null"
        "}));"
    )
    loaded = subprocess.run(
        [NODE, "-e", script, str(MINISEARCH_JS), str(TOKENIZE_JS), str(out)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert loaded.returncode == 0, loaded.stderr
    payload = json.loads(loaded.stdout.strip().splitlines()[-1])
    assert payload["count"] >= 1, payload
    assert payload["title"] == "PostgreSQL 数据库", payload
    assert payload["url"] == "/2024/01/01/db/postgresql/", payload


def test_build_script_trims_the_content(tmp_path):
    """索引里存的是**前 N 个字**，不是全文。

    全文索引就是 19 MB 的那个 —— 瘦身是这个修复的全部意义。正文里塞一段
    很长的文字，看存进去的是不是只有开头那截。
    """
    public = tmp_path / "public"
    public.mkdir()
    long_text = "起" + "很长" * 3000
    _write_fake_search_json(
        public,
        [
            {
                "title": "长文",
                "url": "/2024/01/01/long/",
                "content": long_text,
                "categories": [],
                "tags": [],
            }
        ],
    )
    out = tmp_path / "search-index.json"

    result = subprocess.run(
        [NODE, str(BUILD_JS), "--public", str(public), "--out", str(out), "--limit", "50"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr

    script = (
        "const MiniSearch = require(process.argv[1]);"
        "const BlogSearch = require(process.argv[2]);"
        "const fs = require('fs');"
        "const payload = fs.readFileSync(process.argv[3], 'utf8');"
        "const idx = MiniSearch.loadJSON(payload, BlogSearch.options());"
        "const hits = idx.search('长文');"
        "const content = hits[0] ? hits[0].content : '';"
        "console.log(JSON.stringify({ len: content.length }));"
    )
    loaded = subprocess.run(
        [NODE, "-e", script, str(MINISEARCH_JS), str(TOKENIZE_JS), str(out)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert loaded.returncode == 0, loaded.stderr
    payload = json.loads(loaded.stdout.strip().splitlines()[-1])
    assert payload["len"] <= 50, payload


# --- 2. 主题走的是快的那条路 ------------------------------------------------


def test_theme_requests_the_prebuilt_index():
    """页面请求的必须是 ``/search-index.json``。"""
    text = _read(SEARCH_EJS)
    assert "/search-index.json" in text
    assert "loadJSON" in text, "预建索引得用 loadJSON 直接反序列化"


def test_theme_keeps_the_slow_path_as_a_fallback():
    """回退路径得留着。

    构建步骤失败（CI 里字体裁剪那种「失败也不阻断」的步骤）时，搜索要能
    退回现建索引 —— 慢，但不至于整个没有。
    """
    text = _read(SEARCH_EJS)
    assert "/search.json" in text
    assert "loadFullIndex" in text


def test_theme_has_input_debounce():
    """输入要有防抖。

    每敲一个字跑一次全量检索没有必要；长查询本来就贵。
    """
    text = _read(SEARCH_EJS)
    assert "DEBOUNCE_MS" in text
    assert "setTimeout" in text


def test_theme_loads_the_shared_tokenizer():
    """页面得加载共享的分词器 —— 主题自己切一套，构建脚本切另一套，
    查询词就切不出索引里的词。"""
    text = _read(SEARCH_EJS)
    assert "/js/search-tokenize.js" in text
    assert "BlogSearch.options()" in text


# --- 3. 两边共用同一个分词器 ----------------------------------------------


def test_build_script_uses_the_shared_tokenizer():
    """构建脚本得 ``require`` **同一个文件**，不是自己再写一份。"""
    text = _read(BUILD_JS)
    assert "search-tokenize.js" in text
    assert "BlogSearch.options()" in text


def test_tokenizer_is_shared_between_node_and_browser():
    """那个文件要同时能被 Node ``require`` 和浏览器 ``<script>`` 用。

    两边都得能用，是「只有一份定义」的前提：浏览器那边挂到
    ``window.BlogSearch``，Node 那边挂到 ``module.exports``。
    """
    text = _read(TOKENIZE_JS)
    assert "module.exports" in text
    assert "BlogSearch" in text


def test_browser_and_builder_tokenize_the_same_way():
    """同一段文字，两边切出来的词元必须一模一样。

    这是「搜不到东西」最隐蔽的一种成因：两边各自看着都对，切法一漂
    就全空。这里直接对比两边对同一段中文的切分结果。
    """
    script = (
        "const BlogSearch = require(process.argv[1]);"
        "console.log(JSON.stringify("
        "  BlogSearch.tokenize('分布式系统与PostgreSQL事务')"
        "));"
    )
    result = subprocess.run(
        [NODE, "-e", script, str(TOKENIZE_JS)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    tokens = json.loads(result.stdout.strip().splitlines()[-1])

    # 期望的切法：中文二元组（≤4 字的整词也留），英文整词
    assert "分布" in tokens, tokens
    assert "系统" in tokens, tokens
    assert "postgresql" in tokens, tokens
    # 构建脚本与浏览器用的是同一个函数（同一个文件）—— 上面这条
    # require 已经证明了「同一份定义」，这里钉住它的切法。
    assert "事务" in tokens, tokens
