#!/usr/bin/env python3
"""Reject incomplete public builds, including silent Hexo template failures."""
from collections import Counter
from html import unescape
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urljoin, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'src'))
from blog_builder.study import read, registry
from site_root import rooted_path, site_root


def check_page(html, marker, sw=None):
    if marker not in html:
        raise ValueError('缺少页面标志 '+marker)
    if sw and (html.count('serviceWorker.register(') != 1 or f"serviceWorker.register('{sw}')" not in html):
        raise ValueError('Service Worker 注册次数或挂载路径不正确')
    # Ignore code in script tags and comments, e.g. a literal <body> in inline JS.
    markup = re.sub(r'<!--.*?-->|<script\b[^>]*>.*?</script>', '', html, flags=re.S)
    if len(re.findall(r'<body\b', markup, re.I)) != 1 or markup.lower().count('</body>') != 1:
        raise ValueError('body 标签异常')
    if marker == 'id="study-article"' and not re.search(r'id="articleContent">\s*(?!</div>)[^\s]', markup):
        raise ValueError('文章正文为空')
    scripts = '\n'.join(re.findall(r'<script\b[^>]*>(.*?)</script>', html, flags=re.S | re.I))
    if re.search(r'\bclient_?secret\b[\'" ]*:', scripts, re.I):
        raise ValueError('页面包含 OAuth 私密配置字段')


def verify(public):
    collections, series, posts = registry()
    labs = read(public/'labs/catalog.json')
    root = site_root()
    expected = {'article':[p['url'] for p in posts.values()],
                'collection':[rooted_path('/learning/'+cid+'/') for cid in collections],
                'series':[rooted_path('/learning/'+sid+'/') for sid in series],
                'lab':[l['url'] for l in labs]}
    errors = []

    def file(url):
        path = unquote(urlsplit(url).path)
        if not path.startswith(root+'/') or '..' in path.split('/') or path.startswith(root+'//'):
            raise ValueError(f'站点挂载路径错误：{url}')
        return public/path[len(root)+1:]/('index.html' if path.endswith('/') else '')

    def page(url, marker, themed=True):
        try:
            html = file(url).read_text(encoding='utf-8')
            check_page(html, marker, rooted_path('/sw.js') if themed else None)
            return html
        except (ValueError, OSError) as exc:
            errors.append(f'{url}: {exc}')
            return ''

    if (public/'vip').exists():
        errors.append('公开构建不能含 vip/；请在独立目录干净构建')
    for path in public.rglob('*.html'):
        if not path.stat().st_size:
            errors.append(f'空文件：{path}')
    for asset in ['sw.js','labs/shared/player.js','labs/shared/progress.js','js/study.js',
                  'js/course.js','js/code-reader.js','js/search-worker.js','js/search-tokenize.js','css/study.css','study/courses.json',
                  'recent-posts.json','search-lite.json']:
        if not (public/asset).is_file() or not (public/asset).stat().st_size:
            errors.append(f'缺少资源：{asset}')
    for route, marker in [('/', 'class="home-stats"'), ('/labs/','id="lab-hub"'),
                          ('/picks/','id="reading-picks"'),
                          ('/study/','id="study-home"'), ('/learning/',rooted_path('/journey/')),
                          ('/journey/','id="articleContent"'), ('/updates/','id="articleContent"'),
                          ('/rank/','id="articleContent"')]:
        page(rooted_path(route), marker)
    page(rooted_path('/404.html'), '<h1>404', False)
    for url in expected['article']:
        html = page(url, 'id="study-article"')
        if html and 'data-url="'+url+'"' not in html:
            errors.append(f'文章与登记路径不符：{url}')
    for url in expected['collection'] + expected['series']:
        html = page(url, 'id="articleContent"')
        if html and root:
            content = html.split('id="articleContent"', 1)[1].split('</main>', 1)[0]
            for href in re.findall(r'<a\b[^>]*\bhref="(/(?!/)[^"]*)"', content):
                if not href.startswith(root+'/') or href.startswith(root+root+'/'):
                    errors.append(f'{url} 学习链接挂载路径错误：{href}')
    for cid in {lab['collection'] for lab in labs}:
        url = rooted_path('/labs/'+cid+'/')
        html = page(url, '../shared/player.js', False)
        for src in re.findall(r'<(?:script|link)\b[^>]*?(?:src|href)="([^"]+)"', html):
            target = file(urljoin(url, unescape(src)))
            if not target.is_file() or not target.stat().st_size:
                errors.append(f'{url} 缺少 {src}')
    if not labs or labs != read(ROOT/'source/labs/catalog.json'):
        errors.append('实验目录为空或版本不一致')
    search = read(public/'search-index.json')
    indexed = Counter((d['type'],unquote(d['url'])) for d in search['storedFields'].values())
    wanted = Counter((kind,unquote(url)) for kind, urls in expected.items() for url in urls)
    if not search['index'] or search['documentCount'] != len(wanted) or indexed != wanted:
        errors.append(f'搜索覆盖不符，缺少 {list((wanted-indexed).keys())[:3]}，多出 {list((indexed-wanted).keys())[:3]}')
    scoped = Counter()
    for cid in collections:
        shard = read(public/'search'/(cid+'.json'))
        scoped.update((d['type'],unquote(d['url'])) for d in shard['storedFields'].values())
        if not shard['index']:
            errors.append(f'合集检索为空：{cid}')
    if scoped != wanted:
        errors.append('合集检索与全站覆盖不一致')
    if len(read(public/'search.json')) != len(posts):
        errors.append('降级搜索文章数不符')
    if errors:
        raise SystemExit(f'{len(errors)} 处产物异常：\n'+'\n'.join(errors[:15]))
    print(f'校验通过 {root or "/"}：'+', '.join(f'{k}={len(v)}' for k,v in expected.items()))


if __name__ == '__main__':
    verify(ROOT/'public')
