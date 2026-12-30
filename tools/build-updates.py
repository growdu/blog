#!/usr/bin/env python3
"""生成 /updates/ 和首页摘要。主线提交决定更新时刻，sync 产物决定当前链接。

先跑 tools/sync-hexo.py。--check 校验并统计，不写文件。构建需完整 Git 历史。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from collections import Counter, defaultdict
from html import escape as html_escape
from pathlib import Path
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from site_root import rooted_path, site_root as _site_root
from update_history import SITE_TZ, history

REPO_ROOT = Path(__file__).resolve().parents[1]
POSTS_DIR = REPO_ROOT / 'source' / '_posts'
RULES_FILE = REPO_ROOT / 'data' / 'learning-path.json'
LEDGER_FILE = REPO_ROOT / 'data' / 'updates.json'
OUT_DIR = REPO_ROOT / 'source' / 'updates'
DATA_OUT = REPO_ROOT / 'source' / '_data' / 'updates.json'
PAGE_LIMIT = 50  # 按批次截断，不把同次发布的文章切开
HOME_LIMIT = 3
LABELS = {'collection': '新合集', 'series': '新系列', 'new': '新文章',
          'lab': '新实验', 'revision': '修订', 'expansion': '扩充'}


def _rooted(path):
    return rooted_path(path, root=_site_root())


sys.path.insert(0, str(REPO_ROOT / 'src'))
from blog_builder import corpus


def load_learning_path():
    return corpus


def _catalog(tracks):
    """文章按展平路径、合集和系列按 ID 关联；历史标题与失效 URL 不进产物。"""
    catalog = {}
    for track in tracks:
        cid, tag = track['id'], track['title']
        base = f'/learning/{cid}/'
        catalog[cid, ''] = dict(title=tag, tag=tag, url=_rooted(base))
        for stage in track['stages']:
            sid = stage['id']
            catalog[cid, sid] = dict(title=stage.get('title', sid), tag=tag,
                                     url=_rooted(f'{base}{sid}/'))
            for p in stage['posts']:
                if p['date']:
                    catalog[p['rel']] = dict(title=p['title'], tag=tag, url=p['url'],
                                             published=p['date'])
    return catalog


def _event(target, stamp, batch, kind, lab=False):
    return dict(title=target['title'], tag=target['tag'], url=target['url'],
                date=stamp[:10], stamp=stamp, batch=batch, kind=kind, lab=lab, note='')


def _automatic(catalog, changes):
    # 同日同一地址只列一次。保留最新时刻和批次，但不能把当天新文降级成修订。
    result = {}
    added = set()
    for when, sha, key, kind, lab in changes:
        if key not in catalog:
            continue
        if kind == 'new':
            added.add(key)
        item = _event(catalog[key], when.strftime('%Y-%m-%d %H:%M:%S'), sha, kind, lab)
        row = item['date'], item['url']
        old = result.get(row)
        if old:
            if old['stamp'] >= item['stamp']:
                item, old = old, item
            item['lab'] |= old['lab']
            if 'new' in (old['kind'], item['kind']):
                item['kind'] = 'new'
            elif item['lab']:
                item['kind'] = 'lab'
        result[row] = item
    # 窗口外的旧文和本地尚未提交的新文仍可按原发布日期展示。
    for key, target in catalog.items():
        if 'published' not in target or key in added:
            continue
        stamp = target['published']
        row = stamp[:10], target['url']
        result.setdefault(row, _event(target, stamp, 'date-' + stamp[:10], 'new'))
    return result


def _apply_ledger(rows, catalog, raw):
    """人工说明覆盖同日同页的自动条目，不覆盖真实时间、类型和链接。"""
    root = _site_root()
    targets = {unquote(t['url']): t for t in catalog.values()}
    overview = _rooted('/learning/')
    targets[overview] = dict(url=overview, title='学习路径', tag='')
    seen = set()
    ledger = []
    for section in ('updates', 'exclude'):
        entries = raw.get(section, [])
        if not isinstance(entries, list):
            raise SystemExit(f'data/updates.json {section} 必须为数组')
        for i, entry in enumerate(entries, 1):
            where = f'data/updates.json {section} 第 {i} 条'
            date = entry.get('date', '')
            try:
                if dt.date.fromisoformat(date).isoformat() != date:
                    raise ValueError
            except (ValueError, TypeError):
                raise SystemExit(f'{where} 日期不是 YYYY-MM-DD：{date}')
            url = entry.get('url', '').strip()
            if root and url.startswith(root + '/'):
                url = url[len(root):]
            target = targets.get(unquote(_rooted(url)))
            if not url.startswith('/') or not target:
                raise SystemExit(f'{where} 指不到站内文章或页面：{url}')
            key = date, target['url']
            if key in seen:
                raise SystemExit(f'{where} 同日同页重复或与排除项冲突：{url}')
            seen.add(key)
            if section == 'exclude':
                rows.pop(key, None)
                continue
            title, note = entry.get('title', '').strip(), entry.get('note', '').strip()
            if not title or not note:
                raise SystemExit(f'{where} 缺 title 或 note')
            item = rows.setdefault(key, _event(target, date, 'manual-' + date, 'revision'))
            item.update(title=title, note=note, tag=entry.get('tag') or target['tag'])
            ledger.append(item)
    return ledger


def collect():
    lp = load_learning_path()
    rules = json.loads(RULES_FILE.read_text(encoding='utf-8'))
    tracks, unclassified = lp.classify(lp.read_posts(POSTS_DIR), rules)
    if unclassified:
        raise SystemExit(f'有 {len(unclassified)} 篇文章没归到任何合集，请先补学习路径规则')
    catalog = _catalog(tracks)
    paths = {'docs/' + p['source']: p['rel'] for p in lp.docs_corpus()}
    rows = _automatic(catalog, history(REPO_ROOT, paths, lp.all_track_specs))
    ledger = _apply_ledger(rows, catalog, json.loads(LEDGER_FILE.read_text(encoding='utf-8')))
    items = sorted(rows.values(), key=lambda it: it['stamp'], reverse=True)
    return {'items': items, 'ledger': ledger}


def _batches(items):
    batches = defaultdict(list)
    for item in items:
        batches[item['batch']].append(item)
    return list(batches.values())[:PAGE_LIMIT]


def _summary(group):
    """同次合并跨合集也只占一行，链接落到更新页上该批的明细。"""
    first = group[0]
    tags = list(dict.fromkeys(x['tag'] for x in group if x['tag']))
    counts = Counter(x['kind'] for x in group)
    kind = first['kind']
    title = first['title']
    url = first['url']
    if len(group) > 1:
        url = _rooted('/updates/#batch-' + first['batch'])
        if counts['collection']:
            kind = 'collection'
        elif counts['new']:
            kind = 'expansion'
        elif counts['series']:
            kind = 'series'
        elif counts['lab']:
            kind = 'lab'
        else:
            kind = 'revision'
        name = '、'.join(tags[:3]) + (f'等 {len(tags)} 个合集' if len(tags) > 3 else '')
        if kind == 'collection':
            name = '、'.join(x['title'] for x in group if x['kind'] == 'collection')
        details = []
        additions = []
        if counts['series']:
            additions.append(f"{counts['series']} 个系列")
        if counts['new']:
            additions.append(f"{counts['new']} 篇文章")
        if additions:
            details.append('新增 ' + '、'.join(additions))
        if counts['lab']:
            details.append(f"{counts['lab']} 篇文章接入交互实验")
        if counts['revision']:
            details.append(f"修订 {counts['revision']} 篇文章")
        title = '：'.join(filter(None, [name, '，'.join(details)]))
    return dict(date=first['date'], stamp=first['stamp'], kind=kind, label=LABELS[kind],
                title=title, url=url, tag=first['tag'] if len(group) == 1 and kind != 'collection' else '')


def render_page(items):
    escape = load_learning_path()._md_escape
    lines = ['---', 'title: "最近更新"', 'date: 2026-01-01 00:00:00',
             'type: learning', 'layout: learning', 'crumb_home: true', 'update_batches: true', '---', '',
             '# 最近更新', '',
             '按合入时间（北京时间）列出最近 50 批内容。同一天多次修改只列一次，'
             '链接保留原发布日期。查看全部文章请到[归档](%s)。' % _rooted('/archives/'), '']
    day = ''
    for group in _batches(items):
        first = group[0]
        if day != first['date']:
            day = first['date']
            lines += [f'## {day}', '']
        clock = first['stamp'][11:16]
        if len(group) > 1:
            summary = _summary(group)
            lines += [f'<details class="update-batch" id="batch-{first["batch"]}">',
                      f'<summary>{clock} {summary["label"]} · {html_escape(summary["title"])}</summary>', '']
            clock = ''
        for it in group:
            label = LABELS[it['kind']]
            if it['kind'] == 'new' and it['lab']:
                label += ' · 含实验'
            tag = f' · {it["tag"]}' if it['tag'] and it['kind'] != 'collection' else ''
            prefix = f'{clock} {label}'.strip()
            lines.append(f'- {prefix} [{escape(it["title"])}]({it["url"]}){tag}')
            if it['note']:
                lines.append('  - ' + it['note'])
        lines.append('')
        if len(group) > 1:
            lines += ['</details>', '']
    return '\n'.join(lines)


def build_home_data(items):
    # 先选最近三批；同一天同一合集不刷屏，新合集优先于当天的后续扩充。
    picks = {}
    for group in _batches(items):
        collections = [it for it in group if it['kind'] == 'collection']
        key = group[0]['date'], frozenset(it['tag'] for it in collections or group)
        if key not in picks or collections:
            picks[key] = group
    def priority(group):
        return group[0]['date'], any(it['kind'] == 'collection' for it in group), group[0]['stamp']
    chosen = sorted(picks.values(), key=priority, reverse=True)[:HOME_LIMIT]
    chosen.sort(key=lambda g: g[0]['stamp'], reverse=True)
    return {'generated_at': dt.datetime.now(SITE_TZ).date().isoformat(),
            'items': [_summary(g) for g in chosen]}


def main(argv=None):
    ap = argparse.ArgumentParser(description='生成 /updates/ 与首页更新条数据')
    ap.add_argument('--check', action='store_true', help='只检查，不写文件')
    args = ap.parse_args(argv)
    if not POSTS_DIR.is_dir():
        raise SystemExit('没有 source/_posts/ —— 先跑 python3 tools/sync-hexo.py')
    items = collect()['items']
    counts = Counter(LABELS[it['kind']] for group in _batches(items) for it in group)
    print('最近更新：' + ' / '.join(f'{k} {v}' for k, v in counts.items()))
    if not args.check:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        (OUT_DIR / 'index.md').write_text(render_page(items), encoding='utf-8')
        DATA_OUT.parent.mkdir(parents=True, exist_ok=True)
        home = build_home_data(items)
        revisions = {}
        for item in items:
            if item['kind'] in ('revision', 'lab'):
                revisions.setdefault(unquote(item['url']), item['date'])
        home['revisions'] = revisions
        DATA_OUT.write_text(json.dumps(home, ensure_ascii=False, indent=2)
                            + '\n', encoding='utf-8')
    return 0


if __name__ == '__main__':
    sys.exit(main())
