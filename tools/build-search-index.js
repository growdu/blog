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
 * 改完还剩 1.25 秒的 ``loadJSON``（主线程，同一次会话只付一次）。
 * 那一次也在主线程上，所以主题里让**鼠标移到搜索按钮上**就提前开始加载
 * （见 ``themes/matery/layout/_partial/search.ejs``）——等用户真的点开
 * 输入框时索引多半已经就绪，冻结就落在一个无所谓的时刻。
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
 * 解析命令行参数。只认 ``--public`` / ``--limit`` / ``--out``。
 *
 * 自己解析而不是引一个依赖：CI 里多装一个包就多一个装不上的机会，
 * 而这三个参数用 ``process.argv`` 十几行就够。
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
        id: url || doc.title,
        title: doc.title || '',
        url: url,
        categories: doc.categories || [],
        tags: doc.tags || [],
        content: limit > 0 ? text.slice(0, limit) : ''
    };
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
    const trimmed = docs.map((doc) => trimDoc(doc, opts.limit));
    const started = Date.now();
    index.addAll(trimmed);
    const buildMs = Date.now() - started;

    const serialized = JSON.stringify(index.toJSON());
    fs.writeFileSync(output, serialized);

    const rawBytes = Buffer.byteLength(serialized);
    const gzipBytes = zlib.gzipSync(Buffer.from(serialized)).length;
    const corpusBytes = Buffer.byteLength(JSON.stringify(trimmed));
    console.log(
        `搜索索引：${trimmed.length} 篇，正文前 ${opts.limit} 字，` +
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
