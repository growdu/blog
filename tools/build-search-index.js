#!/usr/bin/env node
/**
 * 站内搜索的索引在**构建期**建好 —— 别让每个访客在自己浏览器里建。
 *
 * 病根
 * ----
 * 原来只有一份 ``public/search.json``（hexo-generator-searchdb 的全文索引），
 * 浏览器在**首次击键**时把它整个下下来，再在**主线程**上建 MiniSearch 索引。
 * 实测（2026-12-05，691 篇）：
 *
 * ==========================  ============  ============  ==========
 * 指标                        改之前         改之后         说明
 * ==========================  ============  ============  ==========
 * ``search.json``（gzip）      4.94 MB        4.94 MB        回退路径才用
 * 首次击键的下载              4.94 MB        1.22 MB        索引瘦身后
 * **主线程建索引**             **13.2 s**     **1.25 s**     挪到构建期
 * 之后每次查询                 ~30 ms         3-20 ms        不变
 * ==========================  ============  ============  ==========
 *
 * 13.2 秒是**冻结**：那段时间里页面上的滚动、点击、输入全都没反应。
 * 用户看到的是「搜索卡死了」。这不是网速问题，是把索引构建放错了地方。
 *
 * 剩下的 loadJSON 和查询交给搜索 Worker。输入框先用 404 页共用的
 * search-lite.json 返回标题命中，完整索引就绪后再补正文与其他类型。
 *
 * 怎么做
 * ------
 * 1. 读 ``public/search.json``（hexo 生成的全文索引）；
 * 2. 每篇正文**只留前 N 个字**（默认 1200）—— 摘要与开头覆盖了绝大多数
 *    检索词，全文留着只是让索引大十几倍。顺带把 HTML 标签去掉：标签本身
 *    会变成词元（「p」「code」「div」全都进了索引），还把字数额度吃掉一半；
 * 3. 用**与浏览器同一份**分词器（``themes/matery/source/js/search-tokenize.js``）
 *    建 MiniSearch 索引；
 * 4. 序列化成 ``public/search-index.json``，浏览器 ``loadJSON`` 直接用。
 *
 * 两边必须用同一个分词器：构建期把正文切成二元组，查询期若用别的切法，
 * 查询词就切不出索引里那些词 —— 索引再大也搜不到。
 *
 * 用法::
 *
 *     node tools/build-search-index.js --public public
 *     node tools/build-search-index.js --public public --limit 600
 *
 * 退出码：0 = 索引写好了；1 = 出错（CI 里降级成一条 ::warning::，
 * 站点退回用 ``search.json`` 现建索引 —— 慢，但还能搜）。
 */

'use strict';

const fs = require('fs');
const path = require('path');
const zlib = require('zlib');

const REPO = path.resolve(__dirname, '..');
const MiniSearch = require(
    path.join(REPO, 'themes/matery/source/libs/minisearch/minisearch.min.js')
);
const BlogSearch = require(
    path.join(REPO, 'themes/matery/source/js/search-tokenize.js')
);

/** 正文保留多少字。1200 字覆盖了标题、摘要与开头段落。 */
const DEFAULT_LIMIT = 1200;

/**
 * 解析命令行参数。``--root`` 可显式覆盖站点挂载点。
 *
 * 自己解析而不是引一个依赖：CI 里多装一个包就多一个装不上的机会，
 * 而这几个参数用 ``process.argv`` 十几行就够。
 */
function parseArgs(argv) {
    const opts = { publicDir: 'public', limit: DEFAULT_LIMIT, out: null };
    for (let i = 0; i < argv.length; i++) {
        const arg = argv[i];
        if (arg === '--public' && argv[i + 1]) {
            opts.publicDir = argv[++i];
        } else if (arg === '--limit' && argv[i + 1]) {
            opts.limit = parseInt(argv[++i], 10);
        } else if (arg === '--out' && argv[i + 1]) {
            opts.out = argv[++i];
        } else if (arg === '--root' && argv[i + 1]) {
            opts.root = argv[++i];
        }
    }
    if (!Number.isFinite(opts.limit) || opts.limit < 0) {
        opts.limit = DEFAULT_LIMIT;
    }
    return opts;
}

/**
 * 把 HTML 标签去掉，只留正文文字。
 *
 * hexo-generator-searchdb 给的 ``content`` 是**渲染后的 HTML**（带
 * ``<p>`` ``<code>`` 之类）。直接索引的话：
 *   * 标签本身成了词元的一部分（「p」「code」「div」全都进了索引）；
 *   * 1200 字的额度被标签吃掉一半，摘要能覆盖的正文更少。
 * 去掉标签再存，索引更小，摘要也更干净。
 */
function stripHtml(html) {
    return String(html || '')
        .replace(/<[^>]+>/g, ' ')
        .replace(/&nbsp;/g, ' ')
        .replace(/\s+/g, ' ')
        .trim();
}

/**
 * 把一篇文档裁成索引里要存的样子。
 *
 * ``id`` —— hexo-generator-searchdb 出的 JSON 没有 id 字段，而 MiniSearch
 * 需要一个唯一主键。url 全站唯一，就用它。
 */
function trimDoc(doc, limit) {
    const url = doc.url || '';
    const text = stripHtml(doc.content);
    return {
        id: doc.type ? `${doc.type}:${doc.id || url}` : url || doc.title,
        type: doc.type || 'article',
        title: doc.title || '',
        url: url,
        categories: doc.categories || [],
        tags: doc.tags || [],
        content: limit > 0 ? text.slice(0, limit) : '',
        // 源码讲解常在文章后半段。只补函数标识符，不保存整篇正文。
        symbols: BlogSearch.symbols(text.slice(limit))
    };
}

function readJson(file) {
    return JSON.parse(fs.readFileSync(file, 'utf8'));
}

// 与 site_root.py 一样读发布时的 root，不能从构建机器上的目录名推断。
function siteRoot() {
    const config = fs.readFileSync(path.join(REPO, '_config.yml'), 'utf8');
    const match = config.match(/^root:\s*['"]?([^\s'"#]+)/m);
    return match ? match[1] : '/';
}

function knowledgeDocs(publicDir, root) {
    const tree = path.join(REPO, 'data/knowledge/content');
    const docs = [];
    const prefix = root.replace(/^\/+|\/+$/g, '');
    for (const item of readJson(path.join(tree, 'collections.json')).items) {
        const collection = readJson(path.join(tree, item.file));
        const url = `${prefix ? '/' + prefix : ''}/learning/${collection.id}/`;
        docs.push({
            type: 'collection', title: collection.title, url,
            content: [collection.subtitle, collection.summary].join(' '),
            tags: [collection.id]
        });
        // 和 build-knowledge.py pages 采用相同的系列清单，含仍有独立页的历史系列。
        for (const sid of collection.series_order) {
            const series = readJson(path.join(tree, 'series', `${collection.id}-${sid}.json`));
            docs.push({
                type: 'series', title: series.title, url: `${url}${sid}/`,
                content: series.summary, categories: [collection.title, sid],
                tags: [collection.id]
            });
        }
    }
    const catalog = [path.join(publicDir, 'labs/catalog.json'), path.join(REPO, 'source/labs/catalog.json')]
        .find(file => fs.existsSync(file));
    if (catalog) {
        for (const lab of readJson(catalog)) {
            docs.push({
                type: 'lab', id: lab.id, title: lab.title, url: lab.url,
                content: lab.question, tags: [lab.collection, ...(lab.topics || [])],
                categories: [lab.collection_title || lab.collection, lab.series, lab.difficulty].filter(Boolean)
            });
        }
    }
    return docs;
}

// Build scoped indexes from registered URLs, never from legacy directory names.
function writeScopes(dir, docs) {
    const courses = path.join(dir, 'study/courses.json');
    if (!fs.existsSync(courses)) return; // standalone index fixtures
    const owner = new Map();
    const scopes = new Map();
    for (const [id, course] of Object.entries(readJson(courses).courses)) {
        const cid = id.split('/')[0];
        if (!scopes.has(cid)) scopes.set(cid, []);
        for (const url of course.articles) owner.set(decodeURIComponent(url), cid);
    }
    for (const doc of docs) {
        const cid = doc.type === 'article' ? owner.get(decodeURIComponent(doc.url)) : doc.tags[0];
        if (!scopes.has(cid)) throw new Error(`没有检索合集：${doc.url}`);
        scopes.get(cid).push(doc);
    }
    const folder = path.join(dir, 'search');
    fs.mkdirSync(folder, {recursive:true});
    for (const [cid, entries] of scopes) {
        if (!/^[a-z0-9-]+$/.test(cid)) throw new Error(`未知合集：${cid}`);
        const index = new MiniSearch(BlogSearch.options());
        index.addAll(entries);
        fs.writeFileSync(path.join(folder, cid + '.json'), JSON.stringify(index));
    }
}

function main() {
    const opts = parseArgs(process.argv.slice(2));
    const publicDir = path.resolve(REPO, opts.publicDir);
    const input = path.join(publicDir, 'search.json');
    const output = opts.out
        ? path.resolve(REPO, opts.out)
        : path.join(publicDir, 'search-index.json');

    if (!fs.existsSync(input)) {
        console.error(
            `找不到 ${input} —— 先跑 hexo generate（npm run build）。`
        );
        return 1;
    }

    const docs = JSON.parse(fs.readFileSync(input, 'utf8'));
    if (!Array.isArray(docs) || !docs.length) {
        console.error(`${input} 里没有文章 —— 索引是空的，不写。`);
        return 1;
    }

    // storeFields 里带上 content：结果卡片要拿它截一段带高亮的摘要。
    // 配置来自共享模块 —— 与浏览器那边逐字一致，loadJSON 才认。
    const indexOptions = BlogSearch.options();

    const index = new MiniSearch(indexOptions);
    const extra = knowledgeDocs(publicDir, opts.root || siteRoot());
    const trimmed = docs.concat(extra).map((doc) => trimDoc(doc, opts.limit));
    const started = Date.now();
    index.addAll(trimmed);
    const buildMs = Date.now() - started;

    const serialized = JSON.stringify(index.toJSON());
    fs.writeFileSync(output, serialized);
    if (!opts.out) writeScopes(publicDir, trimmed);

    const rawBytes = Buffer.byteLength(serialized);
    const gzipBytes = zlib.gzipSync(Buffer.from(serialized)).length;
    const corpusBytes = Buffer.byteLength(JSON.stringify(trimmed));
    console.log(
        `搜索索引：${docs.length} 篇文章，${extra.length} 个知识入口，正文前 ${opts.limit} 字，` +
        `建索引 ${buildMs} ms`
    );
    console.log(
        `  ${path.relative(REPO, output)}：` +
        `raw ${(rawBytes / 1048576).toFixed(2)} MB，` +
        `gzip ${(gzipBytes / 1048576).toFixed(2)} MB` +
        `（语料 ${(corpusBytes / 1048576).toFixed(2)} MB）`
    );
    return 0;
}

if (require.main === module) {
    process.exit(main());
}

module.exports = { parseArgs, trimDoc, stripHtml, DEFAULT_LIMIT };
