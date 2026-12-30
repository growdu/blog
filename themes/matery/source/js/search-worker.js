/* 资源路径由页面传入，保留站点挂载点及同一个内容版本号。 */
'use strict';

let index;

async function request(url, timeout) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeout);
    try {
        const response = await fetch(url, { signal: controller.signal });
        if (!response.ok) throw new Error(String(response.status));
        return await response.text();
    } finally {
        clearTimeout(timer);
    }
}

async function loadIndex(urls) {
    try {
        return MiniSearch.loadJSON(await request(urls.index, 15000), BlogSearch.options());
    } catch (_) {
        if (!urls.full) throw new Error("scope unavailable");
        // 包括返回 HTML 的软 404。仍在 Worker 内建索引，不把全文传回页面。
        const docs = JSON.parse(await request(urls.full, 30000));
        const fallback = new MiniSearch(BlogSearch.options());
        docs.forEach(d => { if (!d.id) d.id = d.url || d.title; });
        fallback.addAll(docs);
        return fallback;
    }
}

self.onmessage = async function (event) {
    const { urls, query, seq } = event.data;
    if (urls) {
        if (typeof fetch !== 'function' || typeof AbortController === 'undefined') {
            self.postMessage({ unavailable: true });
            return;
        }
        try {
            importScripts(urls.library, urls.tokenizer);
            if (typeof MiniSearch === 'undefined' || !self.BlogSearch?.search) throw new Error();
        } catch (_) {
            self.postMessage({ unavailable: true });
            return;
        }
        try {
            index = await loadIndex(urls);
            self.postMessage({ ready: true });
        } catch (_) {
            // 两份资源都失败后保留标题结果，避免页面再下载一次。
            self.postMessage({ failed: true });
        }
        return;
    }
    try {
        const groups = BlogSearch.groupResults(BlogSearch.search(index, query));
        self.postMessage({ seq, groups });
    } catch (_) {
        self.postMessage({ seq, failed: true });
    }
};
