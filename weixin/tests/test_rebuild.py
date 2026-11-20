"""Tests for rebuilding the ledger from the drafts in the box.

The ledger is the only thing that stops the tool from creating the same
draft twice, and it lives in a file that is never committed -- so it is
gone after a machine change, and every article gets a second copy the
next time the tool runs.

Rebuilding it means matching the drafts in the box with the articles of
the corpus by title.  The matching has to be conservative: a wrong
match would point a later run at the wrong draft.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from wechat.cli import main
from wechat.rebuild import (DraftRow, part_number, plan_rebuild)
from wechat.state import PublishState, StateStore


# --- the matching itself -------------------------------------------------


def _post(slug, title):
    return (slug, title)


def _draft(media_id, title):
    return DraftRow(media_id=media_id, title=title)


def test_part_number_reads_the_chinese_numerals():
    assert part_number("一") == 1
    assert part_number("三") == 3
    assert part_number("十") == 10
    assert part_number("十二") == 12
    assert part_number("二十") == 20
    assert part_number("二十三") == 23


def test_a_plain_draft_matches_its_article():
    plan = plan_rebuild([_post("a/one", "第一篇")], [_draft("M1", "第一篇")])

    assert [article.slug for article in plan.articles] == ["a/one"]
    assert plan.articles[0].parts == 1
    assert plan.articles[0].media_ids == ("M1",)
    assert plan.unmatched_drafts == ()


def test_a_split_article_matches_all_its_parts():
    plan = plan_rebuild(
        [_post("a/long", "长文章")],
        [_draft("M1", "长文章（一）"), _draft("M2", "长文章（二）"), _draft("M3", "长文章（三）")],
    )

    assert plan.articles[0].parts == 3
    assert plan.articles[0].media_ids == ("M1", "M2", "M3")


def test_a_draft_that_matches_no_article_is_reported():
    plan = plan_rebuild([_post("a/one", "第一篇")], [_draft("M1", "第一篇"), _draft("M2", "没见过的")])

    assert [draft.media_id for draft in plan.unmatched_drafts] == ["M2"]
    assert plan.matched_drafts == 1


def test_two_articles_with_the_same_title_are_matched_to_neither():
    """A title that two articles share says nothing about which is which."""
    plan = plan_rebuild(
        [_post("a/one", "readme"), _post("b/two", "readme")],
        [_draft("M1", "readme")],
    )

    assert plan.articles == ()
    # The draft is reported rather than guessed at.
    assert [draft.media_id for draft in plan.unmatched_drafts] == ["M1"]
    assert plan.skipped[0][0] == "a/one"


def test_parts_that_are_not_contiguous_are_not_matched():
    """A missing first part means the article is not the one it looks like."""
    plan = plan_rebuild(
        [_post("a/long", "长文章")],
        [_draft("M2", "长文章（二）"), _draft("M3", "长文章（三）")],
    )

    assert plan.articles == ()
    assert plan.skipped


def test_the_same_title_twice_is_not_matched():
    plan = plan_rebuild([_post("a/one", "第一篇")],
                        [_draft("M1", "第一篇"), _draft("M2", "第一篇")])

    assert plan.articles == ()
    assert plan.skipped


def test_an_article_with_a_whole_draft_and_parts_is_not_matched():
    plan = plan_rebuild(
        [_post("a/long", "长文章")],
        [_draft("M0", "长文章"), _draft("M1", "长文章（一）")],
    )

    assert plan.articles == ()
    assert plan.skipped


def test_an_article_without_a_draft_is_simply_not_in_the_plan():
    plan = plan_rebuild([_post("a/one", "第一篇")], [])

    assert plan.articles == ()
    assert plan.skipped == ()
    assert plan.unmatched_drafts == ()


def test_a_long_title_is_matched_by_the_title_the_draft_carries():
    """A title that is too long is cut, so that is the title the draft carries."""
    from wechat.titles import effective_title
    title = "PostgreSQL 数据库复制" + "：主备、故障切换与排障记录" * 4
    assert len(title) > 61

    plan = plan_rebuild([_post("a/long", title)],
                        [_draft("M1", effective_title(title))])

    assert [article.slug for article in plan.articles] == ["a/long"]


# --- the command ----------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    calls = []
    drafts = []

    def log_message(self, *args):
        pass

    def _read_body(self):
        length = int(self.headers.get("Content-Length", "0"))
        return self.rfile.read(length)

    def _json(self, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = self._read_body()
        path = self.path.split("?")[0]
        _Handler.calls.append(path)
        if path.endswith("/stable_token"):
            self._json({"access_token": "TOKEN", "expires_in": 7200})
        elif path.endswith("/draft/batchget"):
            payload = json.loads(body)
            offset = payload.get("offset", 0)
            count = payload.get("count", 20)
            page = _Handler.drafts[offset:offset + count]
            self._json({
                "total_count": len(_Handler.drafts),
                "item": [
                    {
                        "media_id": draft["media_id"],
                        "content": {"news_item": [{"title": draft.get("title", "")}]},
                    }
                    for draft in page
                ],
            })
        else:
            self._json({"errcode": 404, "errmsg": "not found"})


@pytest.fixture
def server():
    _Handler.calls = []
    _Handler.drafts = []
    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield "http://127.0.0.1:{}".format(httpd.server_port)
    httpd.shutdown()


def _write_post(posts_dir, slug, title):
    target = posts_dir / "{}.md".format(slug)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "---\ntitle: \"{}\"\ndate: 2026-11-09 15:00:00\n---\n\n正文一段。\n".format(title),
        encoding="utf-8")
    return slug


def _run(server, posts_dir, out_dir, *extra):
    return main([
        "rebuild-ledger",
        "--posts-dir", str(posts_dir),
        "--out-dir", str(out_dir),
        "--api-base", server,
        "--secrets-file", str(out_dir / "absent.json"),
        *extra,
    ])


def test_the_ledger_is_rebuilt_from_the_box(tmp_path, server, monkeypatch):
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir = tmp_path / "source" / "_posts"
    out_dir = tmp_path / "out"
    _write_post(posts_dir, "a/one", "第一篇")
    _write_post(posts_dir, "a/long", "长文章")
    _Handler.drafts = [
        {"media_id": "M1", "title": "第一篇"},
        {"media_id": "M2", "title": "长文章（一）"},
        {"media_id": "M3", "title": "长文章（二）"},
    ]

    assert _run(server, posts_dir, out_dir, "--apply") == 0

    store = StateStore(out_dir / "state.json")
    assert store.get("a/one").media_id == "M1"
    assert store.get("a/long").media_id == "M2"
    assert store.get("a/long#2").media_id == "M3"
    assert store.get("a/long").parts == 2


def test_the_rebuilt_entries_are_marked_as_older_than_the_pipeline(
        tmp_path, server, monkeypatch):
    """The drafts in the box are older than the current pipeline.

    Saying otherwise would make the next run reuse them as they are
    instead of bringing them up to date.
    """
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir = tmp_path / "source" / "_posts"
    out_dir = tmp_path / "out"
    _write_post(posts_dir, "a/one", "第一篇")
    _Handler.drafts = [{"media_id": "M1", "title": "第一篇"}]

    assert _run(server, posts_dir, out_dir, "--apply") == 0

    from wechat.version import PIPELINE_VERSION
    state = StateStore(out_dir / "state.json").get("a/one")
    assert state.pipeline != PIPELINE_VERSION


def test_a_dry_run_writes_nothing(tmp_path, server, monkeypatch):
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir = tmp_path / "source" / "_posts"
    out_dir = tmp_path / "out"
    _write_post(posts_dir, "a/one", "第一篇")
    _Handler.drafts = [{"media_id": "M1", "title": "第一篇"}]

    assert _run(server, posts_dir, out_dir) == 0

    assert not (out_dir / "state.json").exists()
    report = json.loads((out_dir / "rebuild-ledger-report.json").read_text(encoding="utf-8"))
    assert report["written"] is False
    assert report["matched_articles"] == 1


def test_the_report_says_what_could_not_be_matched(tmp_path, server, monkeypatch,
                                                   capsys):
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir = tmp_path / "source" / "_posts"
    out_dir = tmp_path / "out"
    _write_post(posts_dir, "a/one", "第一篇")
    _Handler.drafts = [
        {"media_id": "M1", "title": "第一篇"},
        {"media_id": "M2", "title": "找不到的文章"},
    ]

    assert _run(server, posts_dir, out_dir) == 0

    report = json.loads((out_dir / "rebuild-ledger-report.json").read_text(encoding="utf-8"))
    assert [item["media_id"] for item in report["unmatched_drafts"]] == ["M2"]
    assert "找不到的文章" in capsys.readouterr().out


def test_the_ledger_is_not_wiped_by_a_rebuild(tmp_path, server, monkeypatch):
    """A rebuild adds what it knows; it does not throw the rest away."""
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir = tmp_path / "source" / "_posts"
    out_dir = tmp_path / "out"
    _write_post(posts_dir, "a/one", "第一篇")
    store = StateStore(out_dir / "state.json")
    store.save("b/kept", PublishState(fingerprint="f", media_id="M9"))
    _Handler.drafts = [{"media_id": "M1", "title": "第一篇"}]

    assert _run(server, posts_dir, out_dir, "--apply") == 0

    assert store.get("b/kept").media_id == "M9"
    assert store.get("a/one").media_id == "M1"


def test_missing_credentials_are_refused(tmp_path, server, monkeypatch):
    monkeypatch.delenv("WX_APPID", raising=False)
    monkeypatch.delenv("WX_APPSECRET", raising=False)
    posts_dir = tmp_path / "source" / "_posts"
    out_dir = tmp_path / "out"

    assert _run(server, posts_dir, out_dir) == 2
    assert "/cgi-bin/draft/batchget" not in _Handler.calls
