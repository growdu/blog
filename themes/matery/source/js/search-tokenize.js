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
    function tokenize(text) {
        if (!text) return [];
        var cleaned = String(text).toLowerCase();
        var out = [];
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
            fields: ['title', 'content', 'categories', 'tags'],
            storeFields: ['title', 'url', 'categories', 'tags', 'content'],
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

    return {
        tokenize: tokenize,
        options: options
    };
});
