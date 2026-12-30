"""最近更新的 Git 输入。只读本地对象，不依赖检出时间、构建机时区或提交文案。"""
from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from docsource import split_fm

SITE_TZ = dt.timezone(dt.timedelta(hours=8))
HISTORY_DAYS = 30
RULES = 'data/learning-path.json'


def _labs(text):
    """实验按路径和锚点识别；仅改变 ?from= 来源参数不算新增。"""
    labs = set(re.findall(r'''data-gpu-lab=["']([^"']+)["']''', text))
    for link in re.findall(r'''(?:\]\(\s*|href=["'])(/labs/[^\s)"'<>]+)''', text):
        url = urlsplit(link)
        labs.add((url.path.rstrip('/'), url.fragment))
    return labs


def _body(text):
    _, body = split_fm(text)
    body = re.sub(r'(?im)^#[ \t]+.*$', '', body, count=1)
    body = re.sub(r'(?is)<(head|style|script|h1)\b[^>]*>.*?</\1>', '', body)
    body = re.sub(r'<!--.*?-->|</?[a-zA-Z][^<>\n]*>', '', body, flags=re.S)
    body = re.sub(r'\]\([^\n)]*\)|https?://\S+', '', body)
    return re.sub(r'[\s*_`~#>|]+', '', body)


def _substantial(before, after):
    """比较连续四字片段。改一个字最多影响四个片段，换行、移动整段基本不计。

    只看净长度会漏掉等长重写，数 diff 行又会把改长段里一个字当成整段重写。
    """
    old, new = _body(before), _body(after)
    if old == new:
        return False
    if abs(len(new) - len(old)) >= 80:
        return True

    def grams(s):
        return Counter(s[i:i + 4] for i in range(len(s) - 3))

    a, b = grams(old), grams(new)
    return max(sum((b - a).values()), sum((a - b).values())) >= 80


def _changes(root: Path, since: int):
    # -m + --first-parent 在旧版 Git 上也能拿到合并相对主线的净变化。
    # -z 避免中文路径被转义；原始对象 ID 交给同一个 cat-file 进程读取。
    data = subprocess.check_output([
        'git', 'log', '--first-parent', '-m', '--full-history', '--raw', '-z',
        '--no-abbrev', '-M', '--format=@%ct %H %P', f'--since=@{since}',
        'HEAD', '--', RULES, 'docs/',
    ], cwd=root)
    fields = iter(data.split(b'\0'))
    for field in fields:
        if not field:
            continue
        if field.startswith(b'@'):
            timestamp, sha, *parents = field[1:].decode().split()
            when = dt.datetime.fromtimestamp(int(timestamp), SITE_TZ)
            continue
        _, _, old, new, status = field.split()
        src = next(fields).decode('utf-8', 'surrogateescape')
        dest = next(fields).decode('utf-8', 'surrogateescape') if status.startswith(b'R') else src
        # 根提交（也包括浅克隆的边界）是基线，不把整站算作当天新增。
        if parents:
            yield when, sha, status[:1], old, new, src, dest


def _read_blob(proc, oid):
    proc.stdin.write(oid + b'\n')
    proc.stdin.flush()
    header = proc.stdout.readline().split()
    if len(header) != 3 or header[1] != b'blob':
        raise ValueError(f'无法读取 Git 对象：{oid!r}')
    content = proc.stdout.read(int(header[2]))
    if proc.stdout.read(1) != b'\n':
        raise ValueError(f'Git 对象不完整：{oid!r}')
    return content.decode('utf-8', 'replace')


def _structure(text, all_track_specs):
    tracks = all_track_specs(json.loads(text))
    return {(t['id'], '') for t in tracks} | {
        (t['id'], s['id']) for t in tracks for s in t['stages']}


def history(root, paths, all_track_specs):
    """倒查主线最近 30 天。路径映射只包含当前可发布的文章，沿重命名追溯。"""
    if subprocess.check_output(['git', 'rev-parse', '--is-shallow-repository'], cwd=root).strip() == b'true':
        raise SystemExit('最近更新需要完整 Git 历史，请使用 fetch-depth: 0 或 git fetch --unshallow')
    head = int(subprocess.check_output(['git', 'log', '-1', '--format=%ct'], cwd=root))
    since = head - HISTORY_DAYS * 86400
    aliases = dict(paths)
    events = []
    with subprocess.Popen(['git', 'cat-file', '--batch'], cwd=root,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        for when, sha, status, old, new, src, dest in _changes(root, since):
            if dest == RULES:
                if status == b'M':
                    previous = _structure(_read_blob(proc, old), all_track_specs)
                    current = _structure(_read_blob(proc, new), all_track_specs)
                    for key in sorted(current - previous):
                        events.append((when, sha, key, 'series' if key[1] else 'collection', False))
                continue
            if dest not in aliases or status not in (b'A', b'M', b'R'):
                continue
            key = aliases[dest]
            if status == b'R':
                aliases[src] = aliases.pop(dest)
            if old == new:
                continue
            after = _read_blob(proc, new)
            if status == b'A':
                events.append((when, sha, key, 'new', bool(_labs(after))))
                del aliases[dest]  # 同路径更早的已删文章不是这一篇
                continue
            before = _read_blob(proc, old)
            if _labs(after) - _labs(before):
                events.append((when, sha, key, 'lab', True))
            elif _substantial(before, after):
                events.append((when, sha, key, 'revision', False))
    if proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, proc.args)
    return events
