"""主题白名单：哪些文章可以进草稿箱。

草稿箱是给读者看的目录，不是语料的镜像。所以「哪一篇能进草稿箱」
是一条**规则**，写在 ``weixin/topics.json`` 里，改规则不用改代码。

这些测试不靠 ``source/_posts``：那是 ``tools/sync-hexo.py`` 生成的本地产物，
不入库，干净检出里根本没有。文章一律现造；只有一条守卫会去碰真实语料，
语料不在时它跳过。
"""

import json
from pathlib import Path

import pytest

from wechat.posts import Post, build_permalink
from wechat.topic import classify, load_spec, matches, select

REPO_ROOT = Path(__file__).resolve().parents[2]
SHIPPED_CONFIG = REPO_ROOT / "weixin" / "topics.json"
SOURCE_POSTS = REPO_ROOT / "source" / "_posts"


def _post(slug, title, categories=(), date="2026-11-09 15:00:00"):
    return Post(
        path=Path("/tmp") / (slug + ".md"),
        slug=slug,
        title=title,
        digest="摘要：" + title,
        permalink=build_permalink(slug, date),
        body="正文",
        categories=tuple(categories),
        date=date,
    )


def _write(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


# --- 读配置 ---------------------------------------------------------------


def test_load_spec_refuses_to_run_without_a_configuration(tmp_path):
    """配置不在，就不知道哪些文章能发——那就停下来。

    退回「全发」比停下来糟得多：读者在草稿箱里会看到本该不发的文章。
    """
    with pytest.raises(ValueError):
        load_spec(tmp_path / "absent.json")


def test_load_spec_reads_the_rules_from_the_file(tmp_path):
    path = _write(tmp_path / "topics.json", {
        "topics": {"database": {"keywords": ["postgres"]}},
    })
    assert load_spec(path) == {"database": {"keywords": ["postgres"]}}


def test_load_spec_refuses_a_file_that_is_not_json(tmp_path):
    path = tmp_path / "topics.json"
    path.write_text("{ 这不是 JSON", encoding="utf-8")
    with pytest.raises(ValueError):
        load_spec(path)


def test_load_spec_refuses_a_file_without_a_topics_object(tmp_path):
    path = _write(tmp_path / "topics.json", {"collections": []})
    with pytest.raises(ValueError):
        load_spec(path)


def test_load_spec_refuses_a_rule_that_is_not_a_list_of_strings(tmp_path):
    path = _write(tmp_path / "topics.json", {
        "topics": {"database": {"keywords": "postgres"}},
    })
    with pytest.raises(ValueError):
        load_spec(path)


def test_load_spec_refuses_a_rule_that_is_not_an_object(tmp_path):
    path = _write(tmp_path / "topics.json", {"topics": {"database": ["postgres"]}})
    with pytest.raises(ValueError):
        load_spec(path)


# --- 判据 -----------------------------------------------------------------


def test_a_post_in_the_postgresql_category_belongs_to_the_topic():
    post = _post("source-tracks/postgresql/x", "WAL 记录类型",
                 ["源码主线", "PostgreSQL", "WAL 与恢复"])
    assert matches(post, {"categories": ["PostgreSQL"]})


def test_a_post_whose_slug_names_postgresql_belongs_to_the_topic():
    post = _post("distributed/storage/postgresql伪双写", "postgresql “伪双写”")
    assert matches(post, {"keywords": ["postgresql"]})


def test_a_post_whose_title_names_postgresql_belongs_to_the_topic():
    post = _post("distributed/notes/x", "opengauss dcf搭建 - 墨天轮")
    assert matches(post, {"keywords": ["opengauss"]})


def test_a_post_under_the_postgresql_tree_belongs_to_the_topic():
    post = _post("source-tracks/postgresql/storage-engine/checkpoint",
                 "Checkpoint 机制")
    assert matches(post, {"paths": ["source-tracks/postgresql/"]})


def test_an_explicitly_listed_post_belongs_to_the_topic():
    """标题和内容都不带关键词的那几篇，靠点名兜住。"""
    post = _post("distributed/ha-and-dr/tptc", "两地三中心")
    assert matches(post, {"slugs": ["distributed/ha-and-dr/tptc"]})


def test_a_post_about_something_else_belongs_to_no_topic():
    post = _post("life/shehui/self-host", "自托管服务全家桶", ["人生"])
    assert not matches(post, {"keywords": ["postgresql"], "paths": ["source-tracks/"]})


def test_the_keyword_matching_ignores_case():
    post = _post("distributed/notes/x", "OpenGauss DCF 网络模块")
    assert matches(post, {"keywords": ["opengauss"]})


def test_the_category_matching_ignores_case():
    post = _post("x", "标题", ["postgresql"])
    assert matches(post, {"categories": ["PostgreSQL"]})


def test_a_post_without_categories_still_matches_on_its_slug():
    post = _post("db/postgresql/x", "标题")
    assert matches(post, {"keywords": ["postgresql"]})


def test_the_matchers_are_a_union():
    """四种判据是并集：命中任意一条就算命中。"""
    post = _post("distributed/notes/x", "标题", ["PostgreSQL"])
    rule = {"categories": ["PostgreSQL"], "keywords": ["mysql"]}
    assert matches(post, rule)


# --- 分类 -----------------------------------------------------------------


def test_classify_names_the_topic_a_post_belongs_to():
    post = _post("source-tracks/postgresql/x", "标题", ["PostgreSQL"])
    assert classify(post, {"postgresql": {"categories": ["PostgreSQL"]}}) == "postgresql"


def test_classify_returns_none_when_no_topic_matches():
    post = _post("life/notes/x", "标题", ["人生"])
    assert classify(post, {"postgresql": {"categories": ["PostgreSQL"]}}) is None


def test_classify_returns_none_when_there_are_no_rules_at_all():
    post = _post("source-tracks/postgresql/x", "标题", ["PostgreSQL"])
    assert classify(post, {}) is None


def test_select_splits_the_posts_into_kept_and_filtered():
    kept_post = _post("source-tracks/postgresql/x", "标题", ["PostgreSQL"])
    other_post = _post("life/notes/x", "标题", ["人生"])
    kept, filtered = select([kept_post, other_post],
                            {"postgresql": {"categories": ["PostgreSQL"]}})
    assert [post.slug for post, _ in kept] == ["source-tracks/postgresql/x"]
    assert [post.slug for post in filtered] == ["life/notes/x"]


def test_select_says_which_topic_each_kept_post_belongs_to():
    kept_post = _post("source-tracks/postgresql/x", "标题", ["PostgreSQL"])
    kept, _ = select([kept_post], {"postgresql": {"categories": ["PostgreSQL"]}})
    assert kept[0][1] == "postgresql"


def test_select_keeps_nothing_when_there_are_no_rules():
    """空规则就是「什么都不属于任何主题」，于是什么都不发。"""
    posts = [_post("a", "A"), _post("b", "B")]
    kept, filtered = select(posts, {})
    assert kept == []
    assert len(filtered) == 2


# --- 入库的那份配置 -------------------------------------------------------


def test_the_shipped_configuration_is_valid():
    rules = load_spec(SHIPPED_CONFIG)
    assert "postgresql" in rules


def test_the_shipped_configuration_keeps_the_postgresql_articles():
    rules = load_spec(SHIPPED_CONFIG)
    post = _post("source-tracks/postgresql/storage-engine/checkpoint",
                 "Checkpoint 机制", ["源码主线", "PostgreSQL", "WAL 与恢复"])
    assert classify(post, rules) == "postgresql"


def test_the_shipped_configuration_keeps_the_scattered_postgresql_articles():
    """散落在别处、没进分类树的 PostgreSQL 文章也要留下。"""
    rules = load_spec(SHIPPED_CONFIG)
    for slug, title in (
        ("distributed/consensus/一文读懂openguass dcf网络模块", "一文读懂openguass dcf网络模块"),
        ("distributed/distributed-storage/postgresql伪双写", "postgresql “伪双写”"),
        ("distributed/field-notes/repmgr网络割裂问题", "repmgr网络割裂问题"),
        ("distributed/ha-and-dr/tptc", "两地三中心"),
    ):
        assert classify(_post(slug, title), rules) == "postgresql", slug


def test_the_shipped_configuration_drops_the_other_articles():
    rules = load_spec(SHIPPED_CONFIG)
    for slug, title in (
        ("life/shehui/self-host", "自托管服务全家桶"),
        ("cluster/corosync/corosync使用", "corosync使用"),
        ("distributed/consensus/常用压缩算法编程", "常用压缩算法编程"),
    ):
        assert classify(_post(slug, title), rules) is None, slug


@pytest.mark.skipif(not SOURCE_POSTS.is_dir(),
                    reason="source/_posts 是本机生成物，不在干净检出里")
def test_the_shipped_configuration_covers_the_whole_postgresql_tree():
    """PostgreSQL 那一棵树里的每一篇都得留下。

    树是作者自己整理的，白名单漏掉树里的一篇，就等于那一篇永远进不了
    草稿箱——而漏掉的原因在结果里看不出来。
    """
    from wechat.posts import discover

    rules = load_spec(SHIPPED_CONFIG)
    posts = discover(SOURCE_POSTS)
    missed = [post.slug for post in posts
              if post.slug.startswith("source-tracks/postgresql/")
              and classify(post, rules) != "postgresql"]
    assert missed == []
