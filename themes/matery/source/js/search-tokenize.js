/**
 * 站内搜索的分词器与索引配置 —— **构建期与浏览器共用同一份**。
 *
 * 为什么要有这个文件
 * ------------------
 * 索引在**构建期**建好（``tools/build-search-index.js``），浏览器只负责
 * 加载与查询。两边必须用**同一个**分词器：构建期把正文切成「二元组」，
 * 查询期若用别的切法，查询词就切不出索引里那些词 —— 索引再大也搜不到。
 *
 * 所以这个文件既被 Node（``require``）拿去做构建期建索引，也被浏览器
 * （``<script src>``）拿去查询。一处定义，两处使用；复制一份的话，
 * 两边迟早会走偏，而症状是「搜不到东西」，很难查。
 *
 * 分词规则
 * --------
 * * 中文（及日文假名以外的 CJK）按**二元组**切：「分布式系统」切成
 *   「分布 / 布式 / 式系 / 系统」，于是「分布」能命中「分布式系统」，
 *   不需要中文分词器。
 * * 长度 ≤ 4 的词额外保留整词，让「事务」「数据库」这类词更准。
 * * 英文与数字按整词切（lowercase）。
 *
 * 索引配置
 * --------
 * ``fields`` 是被索引的字段，``storeFields`` 是**随结果返回**的字段
 * （标题、链接、分类、标签）—— 渲染时要拿它们拼结果卡片。
 *
 * 注意 ``extractField``：MiniSearch 存下来的字段走的是它，分类与标签
 * 原本是数组，存下来时会被 join 成**字符串**（分隔符「·」）。渲染端要按
 * 这个事实写（见 ``tests/test_search_result_fields.py``）。
 */
(function (root, factory) {
    'use strict';
    var api = factory();
    if (typeof module === 'object' && module.exports) {
        module.exports = api;
    }
    if (root) {
        root.BlogSearch = api;
    }
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    var CJK = /[\u4e00-\u9fff]/;
    var CJK_RUN = /[\u4e00-\u9fff]+|[a-z0-9]+/g;

    /**
     * 把一段文本切成检索用的词元。
     *
     * 中文按二元组切，英文数字按整词切。空输入返回空数组 —— MiniSearch
     * 拿到 undefined 会当成字符串处理，行为微妙，不如显式给空数组。
     */
    function tokenize(text, field) {
        if (!text) return [];
        var cleaned = String(text).toLowerCase();
        if (field === 'symbols') return cleaned.split(' ');
        // 索引同时保留完整标识符和原有分词。旧索引仍可用分词查询。
        var out = field ? (cleaned.match(/[a-z0-9]+(?:_[a-z0-9]+)+/g) || []) : [];
        var m;
        CJK_RUN.lastIndex = 0;
        while ((m = CJK_RUN.exec(cleaned)) !== null) {
            var tok = m[0];
            if (CJK.test(tok)) {
                for (var i = 0; i < tok.length - 1; i++) {
                    out.push(tok.substr(i, 2));
                }
                if (tok.length <= 4) out.push(tok);
            } else {
                out.push(tok);
            }
        }
        return out;
    }

    /**
     * MiniSearch 的配置。构建期建索引、浏览器加载索引，用的是同一个。
     *
     * ``idField: 'id'`` —— hexo-generator-searchdb 出的 JSON 没有 id 字段，
     * 由构建脚本从 url 派生（url 全站唯一）。
     *
     * ``storeFields`` 带上 ``content``：结果卡片要拿它截一段带高亮的摘要。
     */
    function options() {
        return {
            idField: 'id',
            fields: ['title', 'content', 'categories', 'tags', 'symbols'],
            storeFields: ['title', 'url', 'categories', 'tags', 'content', 'type'],
            tokenize: tokenize,
            processTerm: function (term) { return String(term || '').toLowerCase(); },
            // 分类与标签是数组；join 成一个字符串再喂给分词器。
            //
            // 分隔符用「·」而不是空格：存下来的**就是显示用的那个串**
            // （MiniSearch 的 saveStoredFields 走同一个 extractField），
            // 用空格的话渲染端只能拿到「数据库 PostgreSQL」，两个分类挤在
            // 一起分不开。用「·」的话既断得开词元，渲染时原样显示也对。
            extractField: function (doc, fieldName) {
                var v = doc[fieldName];
                if (Array.isArray(v)) return v.join(' · ');
                return v == null ? '' : String(v);
            }
        };
    }

    // 截断以外只索引调用名、snake_case 与大小写混合的源码标识符。
    function symbols(text) {
        var names = new Set();
        var re = /\b[a-zA-Z_][a-zA-Z0-9_]{2,99}\b/g;
        var match;
        while ((match = re.exec(text))) {
            var name = match[0];
            if (name.includes('_') || /[a-z][A-Z]/.test(name) || text[re.lastIndex] === '(') {
                names.add(name.toLowerCase());
            }
        }
        return Array.from(names).join(' ');
    }

    // 别名只扩展整个关键词。多词之间仍是 AND，不能把 pg 扩到 pgvector。
    var aliases = [
        ['pg', 'postgres', 'postgresql'], ['wal', '预写日志', 'write ahead log'],
        ['mvcc', '多版本并发控制'], ['vacuum', '垃圾回收'],
        ['llm', '大语言模型', '大模型'], ['rag', '检索增强生成'],
        ['gpu', '图形处理器', '显卡'], ['cuda', '统一计算设备架构'],
        ['lsn', '日志序列号'], ['jit', '即时编译'], ['kv cache', 'kv缓存'],
        ['向量检索', '向量搜索'], ['逻辑复制', 'logical replication']
    ];

    function keywords(q) {
        q = q.trim().toLowerCase().replace(/\(\s*\)/g, '');
        function variants(word) { return aliases.find(group => group.includes(word)) || [word]; }
        var phrase = variants(q);
        return phrase.length > 1 ? [phrase] : q.split(/\s+/).map(variants);
    }

    function titles(docs, q) {
        var parts = keywords(q);
        return docs.filter(function (doc) {
            var title = doc.title.toLowerCase();
            return parts.every(group => group.some(word => title.includes(word)));
        });
    }

    function search(index, q) {
        var parts = keywords(q);
        // 精确标识符与普通分词取并集，兼容没有 symbols 字段的旧索引。
        var groups = parts.map(function (variants) {
            var queries = variants.map(word => ({
                combineWith: 'AND', queries: [word], prefix: variants.length === 1,
                fuzzy: term => variants.length === 1 && term.length >= 4 ? 0.2 : false
            }));
            if (/^[a-z0-9_]+_[a-z0-9_]+$/.test(variants[0])) {
                queries.push({ tokenize: word => [word], prefix: false, fuzzy: false, queries: variants });
            }
            return { combineWith: 'OR', queries: queries };
        });
        var hits = index.search({ combineWith: 'AND', queries: groups }, {
            maxFuzzy: 3,
            boost: { title: 4, tags: 3, categories: 2 },
            // 短中文查询只需二元组，否则「大模型」搜不到「大模型开发」。
            tokenize: word => tokenize(word).filter(t => !CJK.test(t) || t.length <= 2)
        });
        var literal = q.toLowerCase().replace(/\(\s*\)/g, '').trim();
        // 显式函数调用和带下划线的标识符命中完整词时，不掺入相似函数。
        // 没有精确命中（包括旧版索引）才保留原来的分词/前缀/容错结果。
        if (/^[a-z_][a-z0-9_]*$/.test(literal) && /_|\(\s*\)/.test(q)) {
            var exact = hits.filter(hit => hit.terms.includes(literal));
            if (exact.length) hits = exact;
        }
        function rank(hit) {
            var title = (hit.title || '').toLowerCase();
            if (title === literal) return 4;
            if (hit.terms.includes(literal)) return hit.match[literal].includes('title') ? 3 : 2;
            return title.includes(literal) ? 1 : 0;
        }
        hits.sort((a, b) => rank(b) - rank(a) || b.score - a.score);
        return hits;
    }

    // 分类型限量，防止常见词一次把数百篇正文从 Worker 复制回主线程。
    function groupResults(hits) {
        var groups = {};
        var limits = { article: 20, collection: 5, series: 8, lab: 8 };
        hits.forEach(function (hit) {
            var type = Object.prototype.hasOwnProperty.call(limits, hit.type) ? hit.type : 'article';
            var group = groups[type] || (groups[type] = { total: 0, hits: [] });
            if (++group.total <= limits[type]) group.hits.push(hit);
        });
        return groups;
    }

    return {
        tokenize: tokenize,
        options: options,
        symbols: symbols,
        titles: titles,
        search: search,
        groupResults: groupResults
    };
});
