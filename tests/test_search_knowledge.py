"""用真实的构建器、MiniSearch、Worker 和弹窗脚本守住多类型检索。"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
THEME = REPO / "themes/matery"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="需要 Node.js 执行主题脚本")


def run_js(script, *args):
    subprocess.run(
        [NODE, "-e", script, THEME, *args], cwd=REPO, check=True, timeout=30
    )


@pytest.mark.parametrize("root", ["/", "/blog/"])
def test_build_and_search_real_knowledge_tree(tmp_path, root):
    docs = [
        {"title": "PostgreSQL 事务", "url": root + "article/", "content": "填充" * 800 + "heap_insert()"},
        {"title": "heap insert", "url": root + "other/", "content": "heap_insert_more()"},
    ]
    lab = {
        "id": "pg.one", "title": "事务可见性", "collection": "postgresql", "series": "L05",
        "url": root + "labs/postgresql/#one", "question": "事务提交前能读到吗？",
        "topics": ["多版本并发控制"], "difficulty": "beginner",
    }
    (tmp_path / "search.json").write_text(json.dumps(docs))
    (tmp_path / "study").mkdir()
    # Minimal course registry for all real collection/series fixtures, plus a moved article.
    ids = [p.stem for p in (REPO / "data/knowledge/content/collections").glob("*.json")]
    courses = {cid + "/L1": {"articles": []} for cid in ids}
    courses["postgresql/L1"]["articles"] = [root + "article/"]
    courses["linux/L1"]["articles"] = [root + "other/"]
    (tmp_path / "study/courses.json").write_text(json.dumps({"courses": courses}))
    (tmp_path / "labs").mkdir()
    (tmp_path / "labs/catalog.json").write_text(json.dumps([lab]))
    subprocess.run(
        [NODE, REPO / "tools/build-search-index.js", "--public", tmp_path, "--root", root],
        check=True, cwd=REPO, timeout=30,
    )
    run_js(r"""
const assert = require('node:assert/strict');
const [theme, dir, root] = process.argv.slice(1);
const MiniSearch = require(theme + '/source/libs/minisearch/minisearch.min.js');
const B = require(theme + '/source/js/search-tokenize.js');
const idx = MiniSearch.loadJSON(require('fs').readFileSync(dir + '/search-index.json', 'utf8'), B.options());
const scoped = MiniSearch.loadJSON(require('fs').readFileSync(dir + '/search/postgresql.json', 'utf8'), B.options());
assert.deepEqual(B.search(scoped,'heap_insert').map(d => d.url), [root+'article/']);
assert.ok(!scoped.has(root+'other/'));
const search = q => B.search(idx, q);
const hits = search('PG');
for (const [type, path] of Object.entries({ article:'article/', collection:'learning/postgresql/',
        series:'learning/postgresql/L05/', lab:'labs/postgresql/#one' })) {
    assert.ok(hits.some(h => h.type === type && h.url === root + path), type);
}
assert.ok(search('mvcc').some(h => h.type === 'lab'));
assert.ok(search('pg 事务').some(h => h.type === 'article'));
assert.ok(!search('pg 不存在的关键词').length);
assert.deepEqual(search('heap_insert()').map(d => d.url), [root + 'article/']);
assert.ok(search('heap_insert')[0].content.length <= 1200);
assert.ok(search('大模型').some(h => h.type === 'collection'));
assert.equal(B.groupResults(Array(100).fill({title:'old'})).article.hits.length, 20);
""", tmp_path, root)


def test_worker_loads_once_and_recovers_from_soft_404():
    run_js(r"""
const assert = require('node:assert/strict'), fs = require('fs'), vm = require('vm');
const source = process.argv[1] + '/source/js/';
const calls = [], messages = [];
const worker = vm.createContext({
    setTimeout, clearTimeout, AbortController,
    importScripts(...names) { for (const name of names) vm.runInContext(fs.readFileSync(source + name, 'utf8'), worker); },
    postMessage(msg) { messages.push(msg); },
    async fetch(url) {
        calls.push(url);
        return {ok: true, text: async () => url.endsWith('-index.json') ? '<html>404</html>' :
            JSON.stringify([{title:'旧文章', url:'/blog/old/', content:'PostgreSQL WAL'}])};
    }
});
worker.self = worker;
vm.runInContext(fs.readFileSync(source + 'search-worker.js', 'utf8'), worker);
(async () => {
    const urls = {index:'/blog/search-index.json', full:'/blog/search.json',
        library:'../libs/minisearch/minisearch.min.js', tokenizer:'search-tokenize.js'};
    await worker.onmessage({data:{urls}});
    assert.ok(messages[0].ready);
    for (const seq of [1, 2]) {
        await worker.onmessage({data:{seq, query:'pg WAL'}});
        assert.equal(messages[seq].seq, seq);
        assert.equal(messages[seq].groups.article.hits[0].url, '/blog/old/');
    }
    assert.deepEqual(calls, [urls.index, urls.full]);
})().catch(e => {console.error(e); process.exitCode=1});
""")


def test_modal_preview_worker_races_and_fallback():
    run_js(r"""
const assert = require('node:assert/strict'), fs = require('fs'), vm = require('vm');
const theme = process.argv[1];
const ejs = fs.readFileSync(theme + '/layout/_partial/search.ejs', 'utf8');
const code = ejs.match(/<script type="text\/javascript">([\s\S]*?)<\/script>/)[1]
    .replace(/<%-\s*url_for\(\s*["']([^"']+)["']\s*\)\s*%>/g, '/blog$1');
const requests = [], sent = [], events = {}, result = {};
let worker, timer;
const input = {addEventListener(name, fn) { events[name] = fn; }};
function type(value) { events.input.call({value}); if (value) timer(); }
function $(fn) { fn(); }
$.ajax = opts => {
    requests.push(opts.url);
    if (opts.url.endsWith('search-lite.json')) opts.success([{title:'PostgreSQL 入门',url:'/blog/post/',cat:'source-tracks'}]);
    else opts.error();
};
const B = require(theme + '/source/js/search-tokenize.js');
vm.runInNewContext(code, {
    $, BlogSearch: B, setTimeout(fn) { timer = fn; }, clearTimeout() {},
    document: {getElementById: id => id === 'searchInput' ? input : result},
    Worker: class {
        constructor(url) { assert.equal(url, '/blog/js/search-worker.js'); worker = this; }
        postMessage(data) { sent.push(data); }
        terminate() {}
    }
});
assert.equal(requests.length, 0);
events.focus(); events.focus();
assert.deepEqual(requests, ['/blog/search-lite.json']);
type('PG'); type('postgres');
assert.match(result.innerHTML, /PostgreSQL 入门/);
assert.doesNotMatch(result.innerHTML, /source-tracks/);
assert.equal(sent.length, 1);
assert.equal(sent[0].urls.index, '/blog/search-index.json');
worker.onmessage({data:{ready:true}});
assert.equal(sent[1].query, 'postgres');
type('新词');
const groups = B.groupResults(['article','collection','series','lab'].map(type =>
    ({type, title:'新词', url:'/blog/' + type, content:'新词 & text'})));
worker.onmessage({data:{seq:sent[2].seq, groups}});
for (const label of ['文章','合集','系列','实验']) assert.ok(result.innerHTML.includes(label + ' · 1'));
assert.ok(!result.innerHTML.includes('/blog/blog/'));
assert.match(result.innerHTML, /data-group="lab"/);
assert.match(result.innerHTML, /&amp; text/);
worker.onmessage({data:{seq:sent[1].seq, groups:{}}});
assert.match(result.innerHTML, /新词/);
type('');
worker.onmessage({data:{seq:sent[2].seq, groups}});
assert.equal(result.innerHTML, '');
type('PG');
worker.onerror(); // Worker 和页面 MiniSearch 都不可用，仍能打开标题结果。
assert.match(result.innerHTML, /PostgreSQL 入门/);
assert.match(result.innerHTML, /仅显示标题/);
assert.deepEqual(requests, ['/blog/search-lite.json','/blog/libs/minisearch/minisearch.min.js']);
""")
