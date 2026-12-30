"""Exercise the same model join used by the site, including a mounted build."""
import json
from pathlib import Path
import runpy
import sys
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'tools'))
sys.path.insert(0, str(ROOT/'src'))
from blog_builder import study
from site_root import rooted_path


def test_registered_models_and_reading_paths_on_mirror(monkeypatch):
    monkeypatch.setattr(study, 'rooted_path', lambda p: rooted_path(p, root='/blog'))
    labs, pages, syllabus = study.build()
    collections, series, articles = study.registry()
    assert len(pages) == len(articles)
    picks = [item for group in syllabus['picks'] for item in group['items']]
    assert 15 <= len(picks) <= 20
    assert len({p['url'] for p in picks}) == len(picks)
    assert all(p['url'].startswith('/blog/') and p['why'] and p['requires'] for p in picks)
    assert {l['url'] for l in labs if l['recommended']} <= {p['lab']['url'] for p in picks if p['lab']}
    assert set(syllabus['courses']) == set(series) == set(syllabus['guides'])
    assert syllabus['guides']['postgresql/L14']['next'] == 'postgresql/L16'
    assert len(syllabus['routes']['postgresql']) == 3
    for guide in syllabus['guides'].values():
        assert all(l['url'].startswith('/blog/labs/') for l in guide['labs'])
    assert {lab['collection'] for lab in labs} == {
        p.parent.name for p in (ROOT/'themes/matery/source/labs').glob('*/simulation.js')}
    assert len({lab['id'] for lab in labs}) == len(labs)
    assert study.INTRO == {lab['id'] for lab in labs if lab['recommended']}
    for lab in labs:
        assert lab['branches'] > 1 and lab['steps'] > 0 and lab['question']
        assert lab['url'].startswith('/blog/labs/')
        assert lab['articles']
        for article in lab['articles']:
            assert article['url'] in syllabus['courses'][article['group']]['articles']
        assert lab['readings'] and all(r['url'].startswith('/blog/learning/') for r in lab['readings'])
    assert sum(len(l['readings']) for l in labs) == sum(
        len(s.get('labs', [])) for c in collections.values() for s in c.get('series_topics', {}).values())
    embeds = [e for p in pages.values() for e in p['embeds']]
    assert {e['id'] for e in embeds} == study.INTRO
    assert all(e['url'].startswith('/blog/labs/') and e['question'] for e in embeds)
    for entry in pages.values():
        urls = [item['url'] for item in entry['links']]
        assert len(urls) == len(set(urls)) and entry['url'] not in urls
        assert all(url.startswith('/blog/') and not url.startswith('/blog/blog/') for url in urls)
    for track in json.loads((ROOT/'data/learning-path.json').read_text())['tracks']:
        for rule in track.get('spine', []):
            if rule.get('next'):
                page, = [p for path, p in pages.items() if path.split('/', 3)[3] == rule['path_exact']]
                link = page['links'][0]
                assert link['label'] == '主线下一章'
                assert unquote(link['url']).endswith('/'+rule['next']+'/')
    links = {p['url']: {e['url']: e['label'] for e in p['links']} for p in pages.values()}
    for course in syllabus['courses'].values():
        urls = course['articles']
        for here, following in zip(urls, urls[1:]):
            assert following in links[here]
    for a, kind, b in study.read(study.KB/'relations/bridges.json'):
        source = articles[a]['url']
        if kind == 'experiment':
            assert links[source]['/blog/labs/'+b.replace('.', '/#')] == '动手验证'
        else:
            target = articles[b]['url']
            assert (links[source][target], links[target][source]) == study.RELATIONS[kind]


def test_lab_origins_duplicates_and_orphans():
    model = dict(title='demo', question='?', series='L1', options=['yes','no'], steps=3)
    series = {name: {'title':name} for name in ['a/L1','b/L2']}
    owner = {'text':'demo', 'href':'/labs/a/#one'}
    other = {'text':'demo', 'href':'/labs/a/?from=b/L2#one'}
    registered = [owner]
    cols = {'a': {'title':'A', 'series_topics':{'L1':{'labs':registered}}},
            'b': {'title':'B', 'series_topics':{'L2':{'labs':[other]}}}}
    models = {'a.one':model}
    labs, _ = study.catalog(cols, series, models)
    assert len(labs['a.one']['readings']) == 2
    with pytest.raises(ValueError, match='没有登记'):
        study.catalog(cols, series, {**models, 'a.missing':model})
    with pytest.raises(ValueError, match='归属冲突'):
        study.catalog(cols, series, {'a.one':dict(model, series='L2')})
    registered.append(owner)
    with pytest.raises(ValueError, match='归属冲突'):
        study.catalog(cols, series, models)
    registered.pop()
    other['href'] = '/labs/a/?from=a/L1#one'
    with pytest.raises(ValueError, match='来源不匹配'):
        study.catalog(cols, series, models)


def test_page_guard_rejects_empty_or_misconfigured_pages():
    check = runpy.run_path(str(ROOT/'tools/verify-site.py'))['check_page']
    marker = 'id="study-article"'
    sw = "<script>navigator.serviceWorker.register('/blog/sw.js')</script>"
    page = '<body><div id="articleContent"> <code>clientSecret: example</code></div><section '+marker+'></section>'+sw+'</body>'
    check(page, marker, '/blog/sw.js')
    for broken in [page.replace('<code>clientSecret: example</code>', '\n'),
                   page.replace(sw,sw+sw), page.replace('/blog/sw.js','/sw.js'),
                   page.replace(marker,''), page+'<body></body>',
                   page+'<script>const options={clientSecret: null}</script>']:
        with pytest.raises(ValueError):
            check(broken, marker, '/blog/sw.js')


def test_empty_heading_cannot_consume_the_only_paragraph(tmp_path, monkeypatch):
    process = runpy.run_path(str(ROOT/'tools/sync-hexo.py'))['process']
    monkeypatch.setitem(process.__globals__, 'POSTS', str(tmp_path))
    rel = 'source-tracks/engineering/L2-tooling/assemble-work/readme.md'
    assert process(str(ROOT/'docs'/rel), {}, {})
    assert 'This is about assemble.' in (tmp_path/rel).read_text().split('---',2)[2]
