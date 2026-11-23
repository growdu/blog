"""草稿箱里的「同一篇」是怎么认出来的。

草稿箱是读者看得见的地方，多一份就是多一份。这组测试盯住认领的规则：

- 一篇草稿的身份是「哪一篇文章 + 第几部分」；
- 先按「阅读原文」链接认，链接过期了再按标题认；
- 标题认领只在标题只对应一篇文章时成立；
- 文章没了的旧草稿是孤儿，要认出来；合集导览不是。

这些测试不碰 ``source/_posts``——那是本机生成物，干净检出里没有。
"""

import datetime
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from wechat import cli as cli_module
from wechat import dedup as dedup_module
from wechat.cli import main
from wechat.posts import Post, build_permalink
from wechat.prune import article_key
from wechat.publish import WeChatClient
from wechat.split import base_title, part_number
from wechat.titles import effective_title

SOURCE_URL = "https://growdu.cn"


# --- 标题里的分片号 --------------------------------------------------------


def test_part_number_reads_the_part_out_of_a_draft_title():
    assert part_number("深入浅出（一）") == 1
    assert part_number("深入浅出（十二）") == 12
    assert part_number("深入浅出（二十）") == 20


def test_a_whole_article_has_no_part_number():
    assert part_number("深入浅出") is None


def test_a_title_ending_in_parentheses_that_are_not_a_number_is_not_a_part():
    assert part_number("深入浅出（完）") is None
    assert part_number("深入浅出（第二版）") is None


def test_base_title_strips_the_part_suffix():
    assert base_title("深入浅出（一）") == "深入浅出"
    assert base_title("深入浅出（十二）") == "深入浅出"


def test_base_title_leaves_a_title_that_is_not_a_part_alone():
    assert base_title("深入浅出") == "深入浅出"
    assert base_title("深入浅出（完）") == "深入浅出（完）"


def test_the_prune_rule_reads_the_same_part_number():
    """裁剪规则和认领规则得读出同一个分片号。"""
    assert article_key("深入浅出（一）") == ("深入浅出", 1)
    assert article_key("深入浅出（十二）") == ("深入浅出", 12)
    assert article_key("深入浅出") == ("深入浅出", None)


# --- 语料里每篇文章的身份 --------------------------------------------------


def _article(slug, title, date="2026-11-01 15:00:00"):
    return dedup_module.Article(
        slug=slug,
        url=SOURCE_URL + build_permalink(slug, date),
        title=effective_title(title),
    )


def test_an_article_is_recognised_by_its_url():
    index = dedup_module.ArticleIndex([_article("a", "标题")])
    slug, reason = index.resolve(SOURCE_URL + "/2026/11/01/a/", "标题")
    assert slug == "a"
    assert reason == dedup_module.BY_URL


def test_an_article_is_recognised_by_its_title_when_the_url_is_stale():
    """文章搬了家，箱子里那份草稿的链接还是旧地址。"""
    index = dedup_module.ArticleIndex([_article("a", "标题")])
    slug, reason = index.resolve(SOURCE_URL + "/2023/05/17/pgsql/a/", "标题")
    assert slug == "a"
    assert reason == dedup_module.BY_TITLE


def test_a_title_that_several_articles_share_recognises_nothing():
    """两篇文章同名，认错就是拿别人的草稿改。"""
    index = dedup_module.ArticleIndex([
        _article("a", "同名"),
        _article("b", "同名"),
    ])
    slug, reason = index.resolve(SOURCE_URL + "/2023/05/17/pgsql/a/", "同名")
    assert slug is None
    assert reason == dedup_module.AMBIGUOUS


def test_a_draft_that_matches_nothing_is_unknown():
    index = dedup_module.ArticleIndex([_article("a", "标题")])
    slug, reason = index.resolve(SOURCE_URL + "/2023/05/17/pgsql/gone/", "没了")
    assert slug is None
    assert reason == dedup_module.UNKNOWN


def test_a_draft_with_a_part_suffix_is_recognised_by_its_base_title():
    index = dedup_module.ArticleIndex([_article("a", "标题")])
    slug, _ = index.resolve(SOURCE_URL + "/2023/05/17/pgsql/a/", "标题（一）")
    assert slug == "a"


# --- 草稿箱的认领索引 ------------------------------------------------------


def _draft(media_id, title, url, update_time=1000):
    return {"media_id": media_id, "title": title, "source_url": url,
            "update_time": update_time}


def _index(drafts, articles):
    return dedup_module.DraftIndex(drafts, dedup_module.ArticleIndex(articles))


def test_the_draft_of_an_article_is_claimed():
    article = _article("a", "标题")
    index = _index([_draft("M1", "标题", article.url)], [article])
    assert index.claim("a", None) == "M1"


def test_the_draft_of_a_part_is_claimed_apart():
    article = _article("a", "标题")
    index = _index([
        _draft("M1", "标题（一）", article.url),
        _draft("M2", "标题（二）", article.url),
    ], [article])
    assert index.claim("a", 1) == "M1"
    assert index.claim("a", 2) == "M2"


def test_an_article_without_a_draft_is_claimed_by_nothing():
    index = _index([], [_article("a", "标题")])
    assert index.claim("a", None) is None


def test_a_draft_whose_url_is_stale_is_still_claimed():
    """文章搬了家，旧草稿还是这一篇的。"""
    article = _article("a", "标题")
    index = _index([_draft("M1", "标题", SOURCE_URL + "/2023/05/17/pgsql/a/")],
                   [article])
    assert index.claim("a", None) == "M1"


def test_two_drafts_of_the_same_article_and_part_are_a_duplicate():
    article = _article("a", "标题")
    index = _index([
        _draft("OLD", "标题", article.url, update_time=1000),
        _draft("NEW", "标题", article.url, update_time=2000),
    ], [article])
    duplicates = index.duplicates()
    assert len(duplicates) == 1
    assert sorted(duplicates[0][1]) == ["NEW", "OLD"]


def test_the_newest_of_two_duplicates_is_the_one_that_is_claimed():
    article = _article("a", "标题")
    index = _index([
        _draft("OLD", "标题", article.url, update_time=1000),
        _draft("NEW", "标题", article.url, update_time=2000),
    ], [article])
    assert index.claim("a", None) == "NEW"


def test_a_draft_whose_article_is_gone_is_an_orphan():
    """文章改名或删了之后留下的旧草稿。"""
    index = _index(
        [_draft("M1", "旧标题", SOURCE_URL + "/2023/05/17/pgsql/old/")],
        [_article("a", "标题")])
    assert [draft["media_id"] for draft in index.orphans()] == ["M1"]


def test_a_collection_index_is_not_an_orphan():
    """合集导览的链接指向分类归档页，它本来就不是一篇文章。"""
    index = _index(
        [_draft("M1", "「PostgreSQL 源码修炼之路」合集目录",
                SOURCE_URL + "/categories/数据库深入/")],
        [_article("a", "标题")])
    assert index.orphans() == []


def test_a_draft_with_an_ambiguous_title_is_not_an_orphan():
    """两篇文章同名，认不出是哪一篇——但那不代表它没有对应的文章。"""
    index = _index(
        [_draft("M1", "同名", SOURCE_URL + "/2023/05/17/pgsql/x/")],
        [_article("a", "同名"), _article("b", "同名")])
    assert index.orphans() == []


def test_a_draft_of_an_existing_article_is_not_an_orphan():
    article = _article("a", "标题")
    index = _index([_draft("M1", "标题", article.url)], [article])
    assert index.orphans() == []


# --- 认领索引怎么被发布路径用上 -------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    calls = []
    box = []
    added = []
    updated = []
    deleted = []
    stale_media = set()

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
            self._json({"access_token": "TOKEN"})
        elif path.endswith("/media/uploadimg"):
            self._json({"url": "https://mmbiz.qpic.cn/body/1"})
        elif path.endswith("/material/add_material"):
            self._json({"media_id": "COVER_ID"})
        elif path.endswith("/draft/add"):
            article = json.loads(body)["articles"][0]
            _Handler.added.append(article)
            media_id = "DRAFT_{}".format(len(_Handler.added))
            _Handler.box.append({
                "media_id": media_id,
                "update_time": 2000 + len(_Handler.box),
                "content": {"news_item": [article]},
            })
            self._json({"media_id": media_id})
        elif path.endswith("/draft/update"):
            payload = json.loads(body)
            _Handler.updated.append(payload)
            if payload["media_id"] in _Handler.stale_media:
                self._json({"errcode": 40007, "errmsg": "invalid media_id"})
                return
            for item in _Handler.box:
                if item["media_id"] == payload["media_id"]:
                    item["content"] = {"news_item": [payload["articles"]]}
            self._json({"errcode": 0, "errmsg": "ok"})
        elif path.endswith("/draft/delete"):
            _Handler.deleted.append(json.loads(body)["media_id"])
            self._json({"errcode": 0, "errmsg": "ok"})
        elif path.endswith("/draft/batchget"):
            payload = json.loads(body)
            offset = payload.get("offset", 0)
            count = payload.get("count", 20)
            self._json({"item": _Handler.box[offset:offset + count],
                        "total_count": len(_Handler.box)})
        else:
            self._json({"errcode": 404, "errmsg": "not found"})


@pytest.fixture
def server():
    _Handler.calls = []
    _Handler.box = []
    _Handler.added = []
    _Handler.updated = []
    _Handler.deleted = []
    _Handler.stale_media = set()
    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield "http://127.0.0.1:{}".format(httpd.server_port)
    httpd.shutdown()


def test_list_drafts_hands_back_the_url_and_the_time(tmp_path):
    """认领要靠「阅读原文」链接，列表就得把它带回来。"""
    _Handler.box = [{
        "media_id": "M1",
        "update_time": 1234,
        "content": {"news_item": [{
            "title": "标题",
            "content_source_url": "https://growdu.cn/2026/11/01/a/",
        }]},
    }]
    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        client = WeChatClient("appid", "secret",
                              base_url="http://127.0.0.1:{}".format(
                                  httpd.server_port))
        drafts = client.list_drafts()
    finally:
        httpd.shutdown()

    assert drafts[0]["source_url"] == "https://growdu.cn/2026/11/01/a/"
    assert drafts[0]["update_time"] == 1234


def _post_file(tmp_path, slug, title, categories=("源码主线", "PostgreSQL")):
    posts_dir = tmp_path / "source" / "_posts"
    target = posts_dir / (slug + ".md")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "---\ntitle: \"{}\"\ndate: 2026-11-01 15:00:00\ncategories:\n{}---\n\n"
        "正文一段。\n".format(
            title, "".join("  - {}\n".format(c) for c in categories)),
        encoding="utf-8")
    return posts_dir, slug


def test_the_batch_reuses_the_draft_that_is_already_in_the_box(tmp_path, server, monkeypatch):
    """账本是空的，箱里已经有这一篇——那就地更新，不新建第二份。"""
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir, slug = _post_file(tmp_path, "source-tracks/postgresql/wal",
                                 "WAL 记录类型")
    url = SOURCE_URL + build_permalink(slug, "2026-11-01 15:00:00")
    _Handler.box = [{
        "media_id": "EXISTING",
        "update_time": 1000,
        "content": {"news_item": [{
            "title": "WAL 记录类型",
            "content_source_url": url,
        }]},
    }]

    code = main(["batch", "--posts-dir", str(posts_dir),
                 "--out-dir", str(tmp_path / "out"), "--api-base", server,
                 "--any-topic"])

    assert code == 0
    assert _Handler.added == []
    assert [payload["media_id"] for payload in _Handler.updated] == ["EXISTING"]


def test_the_batch_does_not_create_a_second_copy_of_an_article(tmp_path, server, monkeypatch):
    """跑两遍，第二遍不许多出一份。"""
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir, slug = _post_file(tmp_path, "source-tracks/postgresql/wal",
                                 "WAL 记录类型")

    args = ["batch", "--posts-dir", str(posts_dir),
            "--out-dir", str(tmp_path / "out"), "--api-base", server,
            "--any-topic"]
    assert main(args) == 0
    assert len(_Handler.added) == 1

    _Handler.calls = []
    assert main(args) == 0
    assert len(_Handler.added) == 1
    assert _Handler.calls.count("/cgi-bin/draft/add") == 0


def test_the_batch_rebuilds_a_draft_the_ledger_still_remembers(tmp_path, server, monkeypatch):
    """账本记的草稿已经不在箱里了——重新建一份。

    拿一个死掉的 media_id 硬更新，接口只会回一个 40007；那篇文章就永远发
    不出去，而且没人知道为什么。
    """
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir, slug = _post_file(tmp_path, "source-tracks/postgresql/wal",
                                 "WAL 记录类型")
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "state.json").write_text(json.dumps({"posts": {slug: {
        "fingerprint": "旧内容", "media_id": "GONE", "parts": 1,
        "pipeline": 1}}}), encoding="utf-8")
    _Handler.stale_media = {"GONE"}

    code = main(["batch", "--posts-dir", str(posts_dir),
                 "--out-dir", str(out_dir), "--api-base", server,
                 "--any-topic"])

    assert code == 0
    assert len(_Handler.added) == 1


def test_the_box_decides_whether_a_draft_is_gone():
    """40007 也可能是封面素材没了。

    箱里还有这份草稿，就不能当成「草稿没了」——那会把一份好好的草稿换成
    另一份新的，而真正坏掉的是封面。**不拿错误码当证据**，去问箱子。
    """
    article = _article("a", "标题")
    index = _index([_draft("M1", "标题", article.url)], [article])
    assert cli_module._draft_is_gone(index, "M1") is False
    assert cli_module._draft_is_gone(index, "GONE") is True
    # 没有索引就下不了判断，不猜。
    assert cli_module._draft_is_gone(None, "M1") is False


# --- 草稿箱体检：查重篇、清孤儿 -------------------------------------------


def _box_item(media_id, title, url, update_time=1000):
    return {"media_id": media_id, "update_time": update_time,
            "content": {"news_item": [{"title": title,
                                       "content_source_url": url}]}}


def test_the_dedup_command_finds_the_duplicates(tmp_path, server, monkeypatch, capsys):
    """同一篇文章的同一部分，箱里有两份。"""
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir, slug = _post_file(tmp_path, "source-tracks/postgresql/wal",
                                 "WAL 记录类型")
    url = SOURCE_URL + build_permalink(slug, "2026-11-01 15:00:00")
    _Handler.box = [
        _box_item("OLD", "WAL 记录类型", url, update_time=1000),
        _box_item("NEW", "WAL 记录类型", url, update_time=2000),
    ]

    code = main(["dedup", "--posts-dir", str(posts_dir),
                 "--out-dir", str(tmp_path / "out"), "--api-base", server])
    out = capsys.readouterr().out

    assert code == 0
    assert "重份" in out
    assert "OLD" in out
    # 不加 --apply 就不删。
    assert _Handler.deleted == []


def test_the_dedup_command_deletes_the_older_duplicate(tmp_path, server, monkeypatch):
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir, slug = _post_file(tmp_path, "source-tracks/postgresql/wal",
                                 "WAL 记录类型")
    url = SOURCE_URL + build_permalink(slug, "2026-11-01 15:00:00")
    _Handler.box = [
        _box_item("OLD", "WAL 记录类型", url, update_time=1000),
        _box_item("NEW", "WAL 记录类型", url, update_time=2000),
    ]

    code = main(["dedup", "--apply", "--posts-dir", str(posts_dir),
                 "--out-dir", str(tmp_path / "out"), "--api-base", server])

    assert code == 0
    # 留新的一份。
    assert _Handler.deleted == ["OLD"]


def test_the_dedup_command_finds_the_orphans(tmp_path, server, monkeypatch, capsys):
    """文章改名或删了之后留下的旧草稿。"""
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir, _ = _post_file(tmp_path, "source-tracks/postgresql/wal",
                              "WAL 记录类型")
    _Handler.box = [
        _box_item("GONE", "旧标题", SOURCE_URL + "/2023/05/17/pgsql/old/"),
    ]

    code = main(["dedup", "--apply", "--posts-dir", str(posts_dir),
                 "--out-dir", str(tmp_path / "out"), "--api-base", server])
    out = capsys.readouterr().out

    assert code == 0
    assert "孤儿" in out
    assert _Handler.deleted == ["GONE"]


def test_the_dedup_command_leaves_the_collection_index_alone(tmp_path, server, monkeypatch):
    """合集导览的链接指向分类归档页，它不是一篇文章，没有孤儿可言。"""
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir, _ = _post_file(tmp_path, "source-tracks/postgresql/wal",
                              "WAL 记录类型")
    _Handler.box = [
        _box_item("COLL", "「PostgreSQL 源码修炼之路」合集目录",
                  SOURCE_URL + "/categories/数据库深入/"),
    ]

    code = main(["dedup", "--apply", "--posts-dir", str(posts_dir),
                 "--out-dir", str(tmp_path / "out"), "--api-base", server])

    assert code == 0
    assert _Handler.deleted == []


def test_the_dedup_command_forgets_the_deleted_drafts_in_the_ledger(tmp_path, server, monkeypatch):
    """删掉的草稿，账本里那条记录也得去掉——不然下次还会拿它去更新。"""
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir, slug = _post_file(tmp_path, "source-tracks/postgresql/wal",
                                 "WAL 记录类型")
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "state.json").write_text(json.dumps({"posts": {
        slug: {"fingerprint": "旧", "media_id": "GONE", "parts": 1,
               "pipeline": 1}}}), encoding="utf-8")
    _Handler.box = [
        _box_item("GONE", "旧标题", SOURCE_URL + "/2023/05/17/pgsql/old/"),
    ]

    code = main(["dedup", "--apply", "--posts-dir", str(posts_dir),
                 "--out-dir", str(out_dir), "--api-base", server])

    assert code == 0
    state = json.loads((out_dir / "state.json").read_text(encoding="utf-8"))
    assert slug not in state["posts"]


# --- 草稿箱体检：清越界草稿 ------------------------------------------------


def _topics_file(tmp_path, categories=("PostgreSQL",), name="topics.json"):
    """一份主题白名单，放在临时目录里。

    测试不依赖仓库里那一份：仓库那份是给人改的，改了不该把这里的测试带红。
    """
    path = tmp_path / name
    path.write_text(json.dumps({"topics": {
        "postgresql": {"categories": list(categories)}}}), encoding="utf-8")
    return path


def _post(slug, title, categories=()):
    return Post(
        path=Path("/tmp") / (slug + ".md"),
        slug=slug,
        title=title,
        digest="摘要：" + title,
        permalink=build_permalink(slug, "2026-11-01 15:00:00"),
        body="正文",
        categories=tuple(categories),
        date="2026-11-01 15:00:00",
    )


def test_the_index_sees_which_drafts_are_outside_the_whitelist():
    """越界这件事得由语料来判：草稿箱自己不知道自己该不该在。"""
    articles = dedup_module.ArticleIndex.from_posts([
        _post("source-tracks/postgresql/wal", "WAL 记录类型", ("PostgreSQL",)),
        _post("distributed/consensus/压缩算法", "常用压缩算法编程", ("分布式",)),
    ], SOURCE_URL)
    index = dedup_module.DraftIndex([
        _draft("IN", "WAL 记录类型",
               SOURCE_URL + "/2026/11/01/source-tracks/postgresql/wal/"),
        _draft("OUT", "常用压缩算法编程",
               SOURCE_URL + "/2026/11/01/distributed/consensus/压缩算法/"),
    ], articles)
    rules = {"postgresql": {"categories": ["PostgreSQL"]}}

    assert [draft["media_id"] for draft in index.out_of_scope(rules)] == ["OUT"]


def test_an_article_that_cannot_be_identified_counts_as_inside_the_whitelist():
    """认不出是哪一篇的，不算越界。

    「认不出」和「不该在」是两件事。合集导览的链接指向分类归档页，它本来
    就不是一篇文章——它得留在箱里。
    """
    articles = dedup_module.ArticleIndex.from_posts([
        _post("source-tracks/postgresql/wal", "WAL 记录类型", ("PostgreSQL",)),
    ], SOURCE_URL)
    rules = {"postgresql": {"categories": ["PostgreSQL"]}}

    assert articles.in_topic("source-tracks/postgresql/wal", rules) is True
    assert articles.in_topic("语料里没有这一篇", rules) is True
    assert articles.in_topic(None, rules) is True


def test_the_dedup_command_finds_the_drafts_outside_the_topic_whitelist(
        tmp_path, server, monkeypatch, capsys):
    """主题闸只拦新发布的文章，闸上线之前躺进箱里的旧草稿它拦不住。"""
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir, slug = _post_file(tmp_path, "distributed/consensus/压缩算法",
                                 "常用压缩算法编程", categories=("分布式",))
    url = SOURCE_URL + build_permalink(slug, "2026-11-01 15:00:00")
    _Handler.box = [_box_item("OUT", "常用压缩算法编程", url)]

    code = main(["dedup", "--apply", "--posts-dir", str(posts_dir),
                 "--out-dir", str(tmp_path / "out"), "--api-base", server,
                 "--topics-file", str(_topics_file(tmp_path))])
    out = capsys.readouterr().out

    assert code == 0
    assert "越界" in out
    assert _Handler.deleted == ["OUT"]


def test_the_dedup_command_keeps_the_drafts_inside_the_topic_whitelist(
        tmp_path, server, monkeypatch):
    """白名单里的文章，它的草稿当然不能动。"""
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir, slug = _post_file(tmp_path, "source-tracks/postgresql/wal",
                                 "WAL 记录类型")
    url = SOURCE_URL + build_permalink(slug, "2026-11-01 15:00:00")
    _Handler.box = [_box_item("IN", "WAL 记录类型", url)]

    code = main(["dedup", "--apply", "--posts-dir", str(posts_dir),
                 "--out-dir", str(tmp_path / "out"), "--api-base", server,
                 "--topics-file", str(_topics_file(tmp_path))])

    assert code == 0
    assert _Handler.deleted == []


def test_the_dedup_command_leaves_a_draft_it_cannot_identify_alone(
        tmp_path, server, monkeypatch):
    """认不出是哪一篇的草稿不算越界——认不出不等于不该在。

    合集导览的链接指向分类归档页，它本来就不是一篇文章。
    """
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir, _ = _post_file(tmp_path, "source-tracks/postgresql/wal",
                              "WAL 记录类型")
    _Handler.box = [_box_item("COLL", "「PostgreSQL 源码修炼之路」合集目录",
                              SOURCE_URL + "/categories/数据库深入/")]

    code = main(["dedup", "--apply", "--posts-dir", str(posts_dir),
                 "--out-dir", str(tmp_path / "out"), "--api-base", server,
                 "--topics-file", str(_topics_file(tmp_path))])

    assert code == 0
    assert _Handler.deleted == []


def test_the_dedup_command_checks_nothing_when_the_topic_filter_is_off(
        tmp_path, server, monkeypatch):
    """--any-topic 说过滤不要了，于是没有「越界」这回事。"""
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir, slug = _post_file(tmp_path, "distributed/consensus/压缩算法",
                                 "常用压缩算法编程", categories=("分布式",))
    url = SOURCE_URL + build_permalink(slug, "2026-11-01 15:00:00")
    _Handler.box = [_box_item("OUT", "常用压缩算法编程", url)]

    code = main(["dedup", "--apply", "--any-topic",
                 "--posts-dir", str(posts_dir),
                 "--out-dir", str(tmp_path / "out"), "--api-base", server,
                 "--topics-file", str(_topics_file(tmp_path))])

    assert code == 0
    assert _Handler.deleted == []


def test_the_dedup_command_stops_when_the_topic_whitelist_is_missing(
        tmp_path, server, monkeypatch, capsys):
    """白名单不在，就不知道哪一篇该留——宁可停下报错，也不要瞎删。"""
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir, slug = _post_file(tmp_path, "distributed/consensus/压缩算法",
                                 "常用压缩算法编程", categories=("分布式",))
    url = SOURCE_URL + build_permalink(slug, "2026-11-01 15:00:00")
    _Handler.box = [_box_item("OUT", "常用压缩算法编程", url)]

    code = main(["dedup", "--apply", "--posts-dir", str(posts_dir),
                 "--out-dir", str(tmp_path / "out"), "--api-base", server,
                 "--topics-file", str(tmp_path / "没这个文件.json")])
    err = capsys.readouterr().err

    assert code == 2
    assert "主题白名单不在" in err
    assert _Handler.deleted == []
    # 配置不对就别去动线上——一次接口都不该调。
    assert _Handler.calls == []


# --- 草稿箱体检：清旧草稿 --------------------------------------------------


def _midnight(day: str) -> float:
    """某个日期的本机零点。"""
    return datetime.datetime.strptime(day, "%Y-%m-%d").timestamp()


def _three_dated_drafts(tmp_path, server):
    """三篇都在语料里、都在白名单里的文章，各配一个不同时间的草稿。

    链接要指向真文章——指向不存在的地方的草稿会被当成孤儿，那是另一条
    删除理由，测的就不是「过期」了。
    """
    posts_dir = tmp_path / "source" / "_posts"
    urls = []
    for name in ("a", "b", "c"):
        slug = "source-tracks/postgresql/" + name
        target = posts_dir / (slug + ".md")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "---\ntitle: \"文章 {}\"\ndate: 2026-11-01 15:00:00\ncategories:\n"
            "  - PostgreSQL\n---\n\n正文一段。\n".format(name),
            encoding="utf-8")
        urls.append(SOURCE_URL + build_permalink(slug, "2026-11-01 15:00:00"))
    cutoff = _midnight("2026-11-14")
    _Handler.box = [
        _box_item("OLD", "文章 a", urls[0], update_time=int(cutoff - 3600)),
        _box_item("EDGE", "文章 b", urls[1], update_time=int(cutoff)),
        _box_item("NEW", "文章 c", urls[2], update_time=int(cutoff + 3600)),
    ]
    return posts_dir, cutoff


def test_the_dedup_command_finds_the_drafts_older_than_a_date(
        tmp_path, server, monkeypatch, capsys):
    """草稿箱只给得出「最后修改时间」，所以「多老」按最后一次改动算。"""
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir, _ = _three_dated_drafts(tmp_path, server)

    code = main(["dedup", "--apply", "--before", "2026-11-14",
                 "--posts-dir", str(posts_dir),
                 "--out-dir", str(tmp_path / "out"), "--api-base", server,
                 "--topics-file", str(_topics_file(tmp_path))])
    out = capsys.readouterr().out

    assert code == 0
    assert "过期" in out
    # 正好零点的不算「14 号之前」。
    assert _Handler.deleted == ["OLD"]


def test_the_dedup_command_without_a_date_keeps_every_age(
        tmp_path, server, monkeypatch):
    """不给日期就没有「过期」这回事——年龄不是删除理由。"""
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir, _ = _three_dated_drafts(tmp_path, server)

    code = main(["dedup", "--apply", "--posts-dir", str(posts_dir),
                 "--out-dir", str(tmp_path / "out"), "--api-base", server,
                 "--topics-file", str(_topics_file(tmp_path))])

    assert code == 0
    assert _Handler.deleted == []


def test_the_dedup_command_refuses_a_date_it_cannot_read(
        tmp_path, server, monkeypatch, capsys):
    """日期写错了是错，不是「当作没有日期」。"""
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir, _ = _post_file(tmp_path, "source-tracks/postgresql/wal",
                              "WAL 记录类型")
    _Handler.box = [
        _box_item("OLD", "旧草稿", SOURCE_URL + "/2026/11/01/a/",
                  update_time=1),
    ]

    code = main(["dedup", "--apply", "--before", "2026-13-40",
                 "--posts-dir", str(posts_dir),
                 "--out-dir", str(tmp_path / "out"), "--api-base", server,
                 "--topics-file", str(_topics_file(tmp_path))])
    err = capsys.readouterr().err

    assert code == 2
    assert "日期" in err
    assert _Handler.deleted == []


def test_a_draft_that_breaks_two_rules_is_deleted_once(
        tmp_path, server, monkeypatch):
    """一份草稿可以同时踩中好几条——但只该删一次。

    同一篇旧草稿既不在白名单里、又早于日期：两条规则都点了它的名，删两遍
    第二遍就报错了（草稿已经不在箱里）。
    """
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    posts_dir, slug = _post_file(tmp_path, "distributed/consensus/压缩算法",
                                 "常用压缩算法编程", categories=("分布式",))
    url = SOURCE_URL + build_permalink(slug, "2026-11-01 15:00:00")
    _Handler.box = [
        _box_item("BOTH", "常用压缩算法编程", url,
                  update_time=int(_midnight("2026-11-14") - 3600)),
    ]

    code = main(["dedup", "--apply", "--before", "2026-11-14",
                 "--posts-dir", str(posts_dir),
                 "--out-dir", str(tmp_path / "out"), "--api-base", server,
                 "--topics-file", str(_topics_file(tmp_path))])

    assert code == 0
    assert _Handler.deleted == ["BOTH"]
