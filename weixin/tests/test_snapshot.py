"""Tests for the outbox snapshot the WeChat adapter writes.

The snapshot is the publish layer's idempotency key (spec §7.1): the
scheduler reads it to decide whether an article was already published,
and the site reads it to show where an article went.

Two properties matter and are tested here:

- the file name is derived from the content id, so two platforms never
  collide on one article
- the payload holds public information only -- no token, no secret, no
  absolute path of the machine that produced it
"""
import argparse
import json
import os
from pathlib import Path

from wechat.snapshot import (
    SNAPSHOT_KEYS,
    outbox_dir_from_env,
    snapshot_name,
    write_snapshot,
)

# --- naming ----------------------------------------------------------------


def test_the_content_id_becomes_a_flat_file_name():
    assert snapshot_name("database/demo") == "database-demo__wechat.json"


def test_two_platforms_never_collide_on_one_article():
    assert snapshot_name("database/demo") != snapshot_name("database/demo", "toutiao")


def test_the_outbox_directory_can_be_pointed_elsewhere(monkeypatch, tmp_path):
    """The scheduler may run the adapter with a different working directory."""
    monkeypatch.setenv("PUBLISH_OUTBOX_DIR", str(tmp_path))
    assert outbox_dir_from_env() == tmp_path


def test_without_the_environment_variable_it_is_the_repository_one(monkeypatch):
    monkeypatch.delenv("PUBLISH_OUTBOX_DIR", raising=False)
    assert outbox_dir_from_env().name == "outbox"
    assert outbox_dir_from_env().parent.name == "publish"


# --- payload ---------------------------------------------------------------


def test_a_snapshot_holds_exactly_the_contract_fields(tmp_path):
    path = write_snapshot(tmp_path / "a.json", content_id="database/demo",
                          status="drafted", title="一篇文章")
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert set(payload) == set(SNAPSHOT_KEYS)


def test_the_snapshot_says_where_the_article_is_not_yet(tmp_path):
    """A draft is not published: there is no public URL yet."""
    path = write_snapshot(tmp_path / "a.json", content_id="database/demo",
                          status="drafted", title="一篇文章")
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["status"] == "drafted"
    assert payload["published_url"] is None
    assert payload["platform"] == "wechat"
    assert payload["kind"] == "document"


def test_no_credential_ever_reaches_the_snapshot(tmp_path):
    path = write_snapshot(tmp_path / "a.json", content_id="database/demo",
                          status="drafted", title="一篇文章")
    text = path.read_text(encoding="utf-8")
    for secret in ("token", "appsecret", "appid", "secret"):
        assert secret not in text.lower()


def test_the_snapshot_is_rewritten_every_time(tmp_path):
    """The scheduler watches the mtime to know the idempotency key landed.

    A snapshot whose content did not change is still rewritten, otherwise
    the scheduler would read "adapter said success but the key did not
    land" and hand the article over to a human.
    """
    path = tmp_path / "a.json"
    write_snapshot(path, content_id="database/demo", status="drafted", title="一篇文章")
    # 把 mtime 归零再写一次：文件系统的时间戳精度有高有低，
    # 比两个「几乎同时」的 mtime 可靠。
    os.utime(path, (0, 0))
    write_snapshot(path, content_id="database/demo", status="drafted", title="一篇文章")
    assert path.stat().st_mtime_ns != 0


def test_a_new_state_replaces_the_old_one(tmp_path):
    """状态变了，快照要跟着变——不能因为「内容看起来一样」就跳过。"""
    path = tmp_path / "a.json"
    write_snapshot(path, content_id="database/demo", status="failed",
                   title="一篇文章", reason="缺凭据")
    write_snapshot(path, content_id="database/demo", status="drafted",
                   title="一篇文章")
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["status"] == "drafted"


def test_a_failed_attempt_is_retryable_only_when_it_should_be(tmp_path):
    path = write_snapshot(tmp_path / "a.json", content_id="database/demo",
                          status="failed", title="一篇文章",
                          reason="缺凭据", retryable=True)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["retryable"] is True
    assert payload["status"] == "failed"


def test_writing_the_snapshot_creates_the_directory(tmp_path):
    path = write_snapshot(tmp_path / "deep" / "nested" / "a.json",
                          content_id="database/demo", status="drafted", title="一篇文章")
    assert path.is_file()


def test_the_required_fields_are_part_of_the_signature():
    """少一个必填字段就写不出快照——参数本身是必填的。"""
    import inspect

    parameters = inspect.signature(write_snapshot).parameters
    for name in ("content_id", "status", "title"):
        assert parameters[name].default is inspect.Parameter.empty


# --- the content id must be the canonical one --------------------------------


def _post_md(title="一篇讲 PostgreSQL 的文章"):
    return ("---\ntitle: {}\ndate: 2026-11-23 15:00:00\nauthor: growdu\n"
            "categories:\n  - PostgreSQL\n---\n\n## 第一节\n\n一段正文。\n").format(title)


def test_the_snapshot_records_the_canonical_content_id(tmp_path):
    """快照里的 content_id 必须是内容单元的规范 id，不是命令行那个 slug。

    **为什么**：幂等键只能有一个形状。命令行可以只写个短名、可以写别的
    形状——但 outbox 里的 id 必须等于文章相对 ``source/_posts/`` 的路径。
    否则同一篇文章在 outbox 里留下两个 id：发布层的幂等判定看不见它，
    站点的发布索引也找不到它（而它的草稿明明在箱里）。

    2026-11-23 就真出过这个问题：7 篇 postgresql 文章的快照记的是
    搬家前的路径，而文章现在在 ``L1-getting-started/`` 那一层。
    """
    from wechat import cli

    canonical = "source-tracks/postgresql/L1-getting-started/postgresql-core-features"
    posts_dir = tmp_path / "source" / "_posts"
    (posts_dir / canonical).parent.mkdir(parents=True)
    (posts_dir / (canonical + ".md")).write_text(_post_md(), encoding="utf-8")

    args = argparse.Namespace(
        posts_dir=posts_dir,
        slug="postgresql-core-features",          # 只给了短名
        out_dir=tmp_path / "out",
        appid="", appsecret="",                    # 没有凭据：走「拒绝」那条路
        any_topic=True, topics_file=None,
        author="growdu", api_base="http://127.0.0.1:1",
        source_url="https://growdu.cn", publish=False,
    )
    assert cli.cmd_publish(args) == cli.EXIT_REJECTED

    written = sorted(Path(os.environ["PUBLISH_OUTBOX_DIR"]).glob("*.json"))
    assert len(written) == 1, "只应该写一份快照，实际写了 {}".format(len(written))
    assert written[0].name == snapshot_name(canonical)
    payload = json.loads(written[0].read_text(encoding="utf-8"))
    assert payload["content_id"] == canonical


def test_the_snapshot_and_the_ledger_use_the_same_id(tmp_path):
    """adapter 自己的账本与 outbox 快照必须用同一个 id。

    两边都用 ``post.slug`` 才成立：账本按 ``post.slug`` 记（``state.json``
    的键），快照也按 ``post.slug`` 记。有一边用了命令行那个 slug，另一边
    的键就找不到这一篇——「发过了」这件事就记不住。
    """
    from wechat import cli

    canonical = "source-tracks/postgresql/L1-getting-started/postgresql-core-features"
    posts_dir = tmp_path / "source" / "_posts"
    (posts_dir / canonical).parent.mkdir(parents=True)
    (posts_dir / (canonical + ".md")).write_text(_post_md(), encoding="utf-8")

    post = cli._resolve_post(posts_dir, "postgresql-core-features")
    assert post is not None
    assert post.slug == canonical, "解析出来的规范 id 变了"

    args = argparse.Namespace(
        posts_dir=posts_dir, slug="postgresql-core-features",
        out_dir=tmp_path / "out", appid="", appsecret="",
        any_topic=True, topics_file=None, author="growdu",
        api_base="http://127.0.0.1:1", source_url="https://growdu.cn",
        publish=False,
    )
    cli.cmd_publish(args)

    written = sorted(Path(os.environ["PUBLISH_OUTBOX_DIR"]).glob("*.json"))
    payload = json.loads(written[0].read_text(encoding="utf-8"))
    assert payload["content_id"] == post.slug
