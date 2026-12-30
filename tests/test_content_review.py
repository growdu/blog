import json
from pathlib import Path
import runpy

import pytest

TOOLS = Path(__file__).resolve().parents[1]/'tools'


def test_editorial_signals_distinguish_fence_ends_and_historical_mentions():
    signals = runpy.run_path(str(TOOLS/'content-review.py'))['editorial_signals']
    post = dict(title='PostgreSQL 事务', summary='子事务的提交与回滚。')
    assert not list(signals(post, 'PG 12 示例\n```sql\nSELECT 1;\n```\n说明\n```c\nint x;\n```'))
    issues = list(signals(dict(post, summary=''), '当前版本为 PostgreSQL 12\n```\nSELECT 1;\n```'))
    assert sorted(level for level, _ in issues) == [1, 1, 2]


def test_metadata_guard_rejects_mirror_duplicate_and_wrong_series():
    check = runpy.run_path(str(TOOLS/'verify-site.py'))['check_metadata']
    url = 'https://growdu.cn/old/path/'
    tags = f'<link rel="canonical" href="{url}">'
    for name in ['description', 'og:description', 'twitter:description']:
        tags += f'<meta name="{name}" content="A &amp; B">'
    for record in [{'@type':'BlogPosting', 'description':'A & B', 'mainEntityOfPage':{'@id':url}},
                   {'@type':'BreadcrumbList', 'itemListElement':[
                       {'item':'https://growdu.cn/learning/new/L2/'}, {'item':url}]}]:
        tags += f'<script type="application/ld+json">{json.dumps(record)}</script>'
    check(tags, url, 'new/L2')
    with pytest.raises(ValueError, match='正身'):
        check(tags.replace('growdu.cn', 'growdu.github.io/blog'), url, 'new/L2')
    with pytest.raises(ValueError, match='面包屑'):
        check(tags, url, 'old/L2')
