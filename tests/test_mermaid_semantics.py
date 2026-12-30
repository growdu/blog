"""Mermaid 13：能画出 SVG 不等于标签还在。普通测试不依赖浏览器。

复核 S0 快照：先用 tools/check-mermaid.py --docs --json REPORT，再运行
MERMAID_S0_REPORT=REPORT pytest tests/test_mermaid_semantics.py 。这个历史
快照不锁住日常新增的图；后续两次构建的逐图差异用 --baseline REPORT 看。
"""

import json
import os
import runpy
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
check = runpy.run_path(str(REPO / 'tools/check-mermaid.py'))


def test_chrome_retries_only_transient_profile_writes(monkeypatch):
    import errno
    from unittest.mock import Mock

    chrome = check['Chrome']()
    chrome.profile = Mock()
    monkeypatch.setattr(check['time'], 'sleep', lambda _: None)
    busy = OSError(errno.ENOTEMPTY, 'late Chrome write')
    chrome.profile.cleanup.side_effect = [busy, None]
    chrome.__exit__()
    assert chrome.profile.cleanup.call_count == 2
    for error, calls in [(busy, 5), (PermissionError(errno.EACCES, 'denied'), 1)]:
        chrome.profile.cleanup.reset_mock()
        chrome.profile.cleanup.side_effect = error
        with pytest.raises(OSError) as failure:
            chrome.__exit__()
        assert failure.value.errno == error.errno
        assert chrome.profile.cleanup.call_count == calls


def test_only_indexed_docs_are_collected_and_fingerprints_ignore_prose(tmp_path):
    index = tmp_path / 'data/knowledge/content/documents'
    index.mkdir(parents=True)
    (index / 'test.json').write_text(json.dumps({'items': [{'source': 'a.md'}]}))
    (tmp_path / 'other.md').write_text('```mermaid\ngraph LR\nX --> Y\n```')
    diagram = '```mermaid \t\r\ngraph LR\r\nA["&lt;"] --> B\r\n```'
    (tmp_path / 'a.md').write_text('实验链接\n' + diagram + '\n' + diagram, encoding='utf-8')
    sources = check['collect_docs'](tmp_path)
    assert sources == {'graph LR\nA["&lt;"] --> B': ['a.md#1', 'a.md#2']}
    (tmp_path / 'a.md').unlink()
    with pytest.raises(FileNotFoundError):
        check['collect_docs'](tmp_path)


def test_bluestore_state_guard_keeps_all_seven_identifiers():
    path = REPO / 'docs/source-tracks/ceph/L2-architecture/learning-path/06-BlueStore对象与extent.md'
    state, = (src for src in check['FENCE'].findall(path.read_text(encoding='utf-8'))
              if src.startswith('stateDiagram-v2') and 'KV_SUBMITTED' in src)
    names = ['_txc_create', '_txc_aio_submit', '_txc_finish_io', '_txc_apply_kv',
             '_kv_sync_thread', '_txc_committed_kv', '_txc_finish']
    for name in names:
        assert '`' + name + '`' in state
    assert check['missing_identifiers'](state, names) == []
    assert check['missing_identifiers'](state, [n[1:] for n in names]) == sorted(names)


def test_identifier_check_is_exact_and_counts_repeated_labels():
    src = '%% _comment\nBlueStore::_txc_finish\n`_txc_finish`\ntxn_flags'
    labels = ['_txc_finish_io', 'other_txc_finish', '_txc_finish']
    assert check['missing_identifiers'](src, labels) == ['_txc_finish']


def test_semantic_failure_and_render_failure_are_both_reported(monkeypatch):
    class Chrome:
        def cmd(self, *_args):
            pass

        def eval(self, expr):
            if 'JSON.stringify' in expr:
                return json.dumps({'done': True, 'settled': 2, 'ok': 1,
                                   'bad': [{'i': 1, 'msg': 'Invalid date'}],
                                   'labels': {'0': ['txc_create']}})
            return True

    monkeypatch.setattr(check['time'], 'sleep', lambda *_: None)
    sources = {'stateDiagram-v2\n[*] --> A : _txc_create': ['a#1'], 'gantt': ['b#1']}
    result = check['render_all'](Chrome(), list(sources), 'about:blank', 2)
    report = check['build_report'](sources, result)
    assert report['ok'] == 0
    assert {item['message'] for item in report['bad']} == {'Invalid date', 'SVG 丢失标识符：_txc_create'}
    with pytest.raises(ValueError):
        check['compare_baseline'](report, report['fingerprints'])


def test_fingerprint_compares_source_and_labels_separately():
    def report(src, labels):
        return check['build_report']({src: ['a#1']}, {'ok': 1, 'bad': [], 'labels': {'0': labels}})

    old = report('graph LR\nA --> B', ['A', 'B'])
    same = report('graph LR\nA --> B', ['B', ' A '])
    changed = report('graph LR\nA --> B', ['A', 'C'])
    replacement = report('graph LR\nA --> C', ['A', 'C'])
    diff = check['compare_baseline']
    assert not any(diff(old, same['fingerprints']).values())
    assert diff(old, changed['fingerprints'])['changed'] == list(old['fingerprints'])
    assert diff(old, replacement['fingerprints']) == {
        'removed': list(old['fingerprints']), 'added': list(replacement['fingerprints']), 'changed': []}


@pytest.mark.skipif(not os.getenv('MERMAID_S0_REPORT'), reason='需提供 Chrome 全量检查报告')
def test_s0_visible_label_snapshot():
    report = json.loads(Path(os.environ['MERMAID_S0_REPORT']).read_text(encoding='utf-8'))
    rows = report['fingerprints']
    assert report['mermaid'] == '13.0.0'
    assert report['bad'] == []
    assert report['ok'] == report['total'] == len(rows) == 1687
    assert set(rows) == {check['fingerprint'](src) for src in check['collect_docs'](REPO)}
    pairs = sorted(key + ':' + row['labels'] for key, row in rows.items())
    assert check['fingerprint']('\n'.join(pairs)) == (
        '1c0568a47e091f58cfd893723c38192d2f401e7e24fad90a6c2ab202a69015b5')
