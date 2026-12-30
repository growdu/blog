#!/usr/bin/env python3
"""Offline editorial queue. stdout is JSON; never ship this report to public/.

python tools/check-mermaid.py --docs --json /tmp/diagrams.json
python tools/content-review.py --mermaid /tmp/diagrams.json \
  --source postgresql=/work/ai/cwork/postgres-rel18_7 \
  --source postgresql=/work/ai/cwork/openGauss-server > /tmp/review.json

Repeat --source TRACK=DIR for multi-tree tracks. TRACK means the directory
under docs/source-tracks, not a collection inferred from an old permalink.
"""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
import runpy
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'src'))
sys.path.insert(0, str(ROOT/'tools'))
from blog_builder.study import read, registry


def editorial_signals(post, body):
    if not post['title'].strip() or not post.get('summary', '').strip():
        yield 1, '核对标题和摘要'
    if len(re.sub(r'[A-Za-z0-9_]+', 'x', post['title']).replace(' ', '')) > 20:
        yield 2, '复核标题长度'
    # Pair fences, so a closing fence isn't mistaken for unlabelled code.
    blocks = re.finditer(r'^```([^\n]*)\n.*?^```[ \t]*$', body, re.M | re.S)
    if any(not block[1].strip() for block in blocks):
        yield 2, '未标语言的代码块，确认是否为纯文本'
    if re.search(r'(?:最新|当前|目前).{0,15}(?:PostgreSQL|PG)\s*(?:9\.\d|1[0-6])\b', body, re.I):
        yield 1, '复核旧版本的时效表述（历史叙述可保留）'


def review(sources, diagrams=None):
    collections, series, posts = registry()
    flags = defaultdict(list)
    tracks, bodies, orders = defaultdict(list), defaultdict(list), defaultdict(list)
    def flag(path, priority, reason):
        flags[path].append((priority, reason))

    first = {}
    for post in posts.values():
        group = post['group']
        first[group] = min(first.get(group, post['order']), post['order'])
    for post in posts.values():
        path = post['source']
        tracks[Path(path).parts[2]].append(ROOT/path)
        text = (ROOT/path).read_text(encoding='utf-8')
        body = re.sub(r'^---\n.*?\n---\n', '', text, count=1, flags=re.S)
        flags[path].extend(editorial_signals(post, body))
        if len(body) > 500:
            bodies[re.sub(r'\s+', '', re.sub(r'^# .*$', '', body, flags=re.M))].append(path)
        group = post['group']
        cid, sid = group.split('/')
        orders[group, post['order']].append(path)
        if sid not in collections[cid]['series_order'] or group not in series:
            flag(path, 0, '系列顺序未登记')
        if post['order'] == first[group] and not (collections[cid].get('prerequisites') or
                collections[cid].get('series_topics', {}).get(sid, {}).get('prerequisites')):
            flag(path, 2, '系列入口未说明前置要求，确认是否适合零基础')
    for groups, reason in [(bodies, '正文相同'), (orders, '系列篇序重复')]:
        for paths in groups.values():
            if len(paths) > 1:
                for path in paths:
                    flag(path, 1, reason+'：'+', '.join(p for p in paths if p != path))

    links = runpy.run_path(str(ROOT/'tools/check-internal-links.py'))['check_docs']()
    for row in links['broken']:
        flag('docs/'+row['source'], 0, f"相对链接 L{row['line']}：{row['target']}")

    citations = runpy.run_path(str(ROOT/'tools/check-source-citations.py'))
    if sources.keys() - tracks.keys():
        raise ValueError(f'未知母稿目录：{sources.keys() - tracks.keys()}')
    for track, roots in sources.items():
        if not roots or not all(p.is_dir() for p in roots):
            raise ValueError(f'{track} 源码树缺失，不能核查')
        prefixes = list(citations['TRACK_PREFIXES'].get(track, ()))
        files = list(citations['TRACK_ROOT_FILES'].get(track, ()))
        if track == 'linux-kernel':
            prefixes.extend(citations['KERNEL_TREES'])
            files.extend(citations['KERNEL_ROOT_FILES'])
        checker = citations['Checker'](roots, ROOT/'docs/source-tracks'/track, prefixes, files)
        for doc in tracks[track]:
            checker.check_doc(doc)
        for doc, line, msg in checker.problems:
            if '文件不存在' in msg:
                flag(str(doc.relative_to(ROOT)), 1, f'未核查，确认是否缺少对应源码树 L{line}：{msg}')
            else:
                flag(str(doc.relative_to(ROOT)), 0, f'源码引用 L{line}：{msg}')
        for doc, line, msg in checker.audit_findings:
            flag(str(doc.relative_to(ROOT)), 1, f'未识别的源码锚 L{line}：{msg}')

    if diagrams is not None:
        mermaid = runpy.run_path(str(ROOT/'tools/check-mermaid.py'))
        current = mermaid['collect_docs'](ROOT)
        if {mermaid['fingerprint'](src) for src in current} != set(diagrams['fingerprints']):
            raise ValueError('图表清单与母稿不符，请重跑 check-mermaid.py --docs')
        for row in diagrams['bad']:
            for location in current[row['source']]:
                path, number = location.rsplit('#', 1)
                flag(path, 0, f"Mermaid 第 {number} 图：{row['message'].splitlines()[0]}")
    queue = [dict(source=path, priority=min(p for p, _ in issues),
                  reasons=[s for _, s in sorted(issues)]) for path, issues in flags.items() if issues]
    return dict(articles=len(posts), relative_links=links['total'],
                source_checked={t: [p.name for p in roots] for t, roots in sources.items()},
                source_skipped=sorted(tracks.keys()-sources.keys()),
                diagrams=diagrams['total'] if diagrams is not None else '未核查',
                queue=sorted(queue, key=lambda r: (r['priority'], r['source'])))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='内部复核清单：0 优先定位，1 内容复核，2 编辑建议。不是文章评分。')
    parser.add_argument('--source', action='append', default=[], metavar='TRACK=DIR')
    parser.add_argument('--mermaid', type=Path, help='check-mermaid.py --docs --json 输出')
    args = parser.parse_args()
    sources = defaultdict(list)
    for pair in args.source:
        track, _, directory = pair.partition('=')
        if not directory:
            parser.error('请显式指定 TRACK=DIR')
        sources[track].append(Path(directory).resolve())
    print(json.dumps(review(sources, read(args.mermaid) if args.mermaid else None), ensure_ascii=False, indent=2))
