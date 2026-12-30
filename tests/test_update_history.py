"""用独立 Git 仓库验证主线时间、过滤、修订覆盖与首页摘要，不依赖站点产物。"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import subprocess

import pytest


@pytest.fixture
def tool():
    path = Path(__file__).resolve().parents[1] / 'tools' / 'build-updates.py'
    spec = importlib.util.spec_from_file_location('build_updates', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_first_parent_history_and_rename(tmp_path, tool):
    def git(*args, clock='2026-12-29T02:00:00Z'):
        env = dict(os.environ, GIT_AUTHOR_DATE=clock, GIT_COMMITTER_DATE=clock)
        subprocess.run(['git', '-c', 'user.name=test', '-c', 'user.email=test@example.org',
                        '-c', 'commit.gpgsign=false', *args], cwd=tmp_path, env=env,
                       capture_output=True, check=True)

    def commit(name, clock):
        git('add', 'docs', 'data')
        git('commit', '-m', name, clock=clock)

    git('init')
    git('checkout', '-b', 'primary')
    rules = tmp_path / 'data' / 'learning-path.json'
    rules.parent.mkdir()
    rules.write_text('{"tracks": []}')
    docs = tmp_path / 'docs'
    docs.mkdir()
    old = docs / '原稿.md'
    old.write_text('# 起步\n原有内容\n')
    commit('基线不是新增', '2026-12-28T01:00:00Z')
    git('checkout', '-b', 'feature')
    rules.write_text(json.dumps({'tracks': [{'id': 'demo', 'stages': [{'id': 'L1'}]}]}))
    post = docs / '包' / 'index.md'
    post.parent.mkdir()
    post.write_text('# 示例\n[排序](/labs/demo/?from=x#sort)')
    commit('新合集和文章', '2026-12-28T03:00:00Z')
    git('checkout', 'primary')
    git('merge', '--no-ff', 'feature', '-m', '上线', clock='2026-12-28T16:20:31Z')
    post.rename(docs / '改名.md')
    old.write_text('# 标题\n原有内容\n' + '针对边界情形补了一组实验。' * 10)
    commit('仅迁移新文，实质修订旧文', '2026-12-29T01:00:00Z')
    old.write_text(old.read_text() + '\n[运行](/labs/demo/#test)')
    commit('新增实验', '2026-12-29T01:00:02Z')
    old.write_text('---\ntags: [新的分类]\n---\n' + old.read_text().replace(
        '# 标题', '# 新标题').replace('/#test', '/?from=entry#test'))
    commit('仅来源参数、标题和标签变化', '2026-12-29T01:00:03Z')

    lp = tool.load_learning_path()
    paths = {'docs/' + p['source']: p['rel'] for p in lp.docs_corpus(docs)}
    changes = tool.history(tmp_path, paths, lp.all_track_specs)
    assert [(when.strftime('%Y-%m-%d %H:%M:%S'), key, kind, lab)
            for when, _, key, kind, lab in changes] == [
        ('2026-12-29 09:00:02', '原稿', 'lab', True),
        ('2026-12-29 09:00:00', '原稿', 'revision', False),
        ('2026-12-29 00:20:31', ('demo', ''), 'collection', False),
        ('2026-12-29 00:20:31', ('demo', 'L1'), 'series', False),
        ('2026-12-29 00:20:31', '改名', 'new', True),
    ]
    assert len({row[1] for row in changes[2:]}) == 1


def test_body_noise_and_rewrite(tool):
    from update_history import _labs, _substantial
    body = '这是很长的正文。' * 80
    assert not _substantial('# 旧标题\n' + body, '# ' + '新标题' * 50 + '\n' + body)
    assert not _substantial(body, body[:80] + '\n\n' + body[80:] + '。')
    assert not _substantial(body, body.replace('很长', '很短', 1))
    assert not _substantial('[说明](https://a.org/' + 'x' * 150 + ')', '[说明](/b)')
    assert not _substantial('<head>' + body + '</head>正文', '<head></head>正文')
    assert _substantial('一' * 120, '二' * 120)
    assert _labs('<div data-gpu-lab="cuda">') == {'cuda'}
    assert _labs('[演示](/labs/redis/?from=pg#hash)') == _labs('<a href="/labs/redis/#hash">')


def test_same_day_order_canonical_url_and_ledger(tool, monkeypatch):
    monkeypatch.setattr(tool, '_site_root', lambda: '/blog')
    target = dict(title='甲', tag='合集', published='2024-01-01 01:02:03',
                  url='/blog/2024/01/01/%E7%94%B2/')
    catalog = {'a': target, 'b': dict(target, title='乙', url='/blog/2024/01/01/b/')}
    now = dt.datetime(2026, 12, 30, 12, 10, 15)
    earlier = now - dt.timedelta(seconds=1)
    rows = tool._automatic(catalog, [
        (now, 'a1', 'a', 'revision', False), (earlier, 'b1', 'b', 'revision', False),
        (earlier, 'a0', 'a', 'new', True)])
    assert len(rows) == 3  # 甲不再以首发日期重复列出，乙保留原首发
    manual = dict(date='2026-12-30', title='更正说明', url='/2024/01/01/甲/', note='新增实验')
    tool._apply_ledger(rows, catalog, {'updates': [manual], 'exclude': [
        dict(date='2026-12-30', url='/2024/01/01/b/')]})
    item = rows['2026-12-30', target['url']]
    assert (item['stamp'], item['kind'], item['lab'], item['note']) == (
        '2026-12-30 12:10:15', 'new', True, '新增实验')
    assert len(rows) == 2
    with pytest.raises(SystemExit, match='冲突'):
        tool._apply_ledger(rows, catalog, {'updates': [manual], 'exclude': [manual]})
    with pytest.raises(SystemExit, match='指不到'):
        tool._apply_ledger(rows, catalog, {'exclude': [dict(manual, url='/unknown/')]})


def test_home_diversity_and_batch_links(tool, monkeypatch):
    monkeypatch.setattr(tool, '_site_root', lambda: '/blog')
    def item(batch, kind, tag, stamp):
        return tool._event(dict(title=tag, tag=tag, url=f'/blog/{batch}/'),
                           '2026-12-30 ' + stamp, batch, kind)

    items = [item('a', 'lab', 'PG', '11:10:00'), item('a', 'lab', 'Redis', '11:10:00'),
             item('b', 'new', '算法', '11:09:01'), item('b', 'series', '算法', '11:09:01'),
             item('c', 'revision', '算法', '11:09:00'), item('d', 'revision', '旧文', '11:08:00'),
             item('e', 'collection', '新合集', '09:00:00')]
    home = tool.build_home_data(items)['items']
    assert [x['label'] for x in home] == ['新实验', '扩充', '新合集']
    assert '2 篇文章接入交互实验' in home[0]['title']
    assert '1 个系列、1 篇文章' in home[1]['title']
    assert home[2]['url'] == '/blog/e/'
    monkeypatch.setattr(tool, 'PAGE_LIMIT', 2)
    page = tool.render_page(items)
    assert page.count('](/blog/') == 5  # 归档 + 两个完整批次
    for row in home[:2]:
        assert row['url'].startswith('/blog/updates/#')
        assert 'id="' + row['url'].split('#')[1] + '"' in page
    assert '/blog/blog/' not in page
