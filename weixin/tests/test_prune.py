"""草稿箱清理：哪些草稿该删，哪些该留。

清理草稿是**不可逆**的：删掉的一篇，除非重新发一遍，否则就没了。
所以这个模块的判据必须是**显式的、可复核的**——每一条判据都要能
说清楚「为什么这一篇要删」。

三层测试：

- 判据本身（``wechat.prune``）：纯函数，不碰网络；
- 客户端读整箱草稿（``draft/batchget`` 带正文）：对着假服务器打，
  确认正文真的回来了、分页真的走完了；
- 工具脚本（``weixin/tools/prune-drafts.py``）：预检不删，``--apply``
  才删，而且只删该删的那些。
"""
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from wechat.prune import Draft, article_key, plan_prune
from wechat.publish import WeChatClient, WeChatError

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOL = REPO_ROOT / "weixin" / "tools" / "prune-drafts.py"


def _load_tool():
    """按路径加载 ``weixin/tools/prune-drafts.py``。

    ``tools/`` 不是包，所以走文件加载。模块顶层只做 import 和路径
    拼装，没有副作用。
    """
    spec = importlib.util.spec_from_file_location("prune_drafts_tool", TOOL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


prune_tool = _load_tool()


# --- 标题与分片 ----------------------------------------------------------


def test_part_title_is_split_into_the_article_and_the_part():
    assert article_key("深入浅出（一）") == ("深入浅出", 1)
    assert article_key("深入浅出（十二）") == ("深入浅出", 12)
    assert article_key("深入浅出（二十）") == ("深入浅出", 20)


def test_a_title_without_a_part_number_is_left_alone():
    """整篇的标题没有分片后缀，带括号但不是分片的也不是。"""
    assert article_key("深入浅出") == ("深入浅出", None)
    assert article_key("深入浅出（完）") == ("深入浅出（完）", None)


def test_the_part_number_is_read_off_the_title():
    assert Draft("M1", "深入浅出（三）").part_number == 3
    assert Draft("M1", "深入浅出（三）").base_title == "深入浅出"
    assert Draft("M1", "深入浅出").part_number is None


# --- 短稿判据 ------------------------------------------------------------


def test_short_drafts_go_and_long_ones_stay():
    drafts = [Draft("M1", "短的", "x" * 10),
              Draft("M2", "长的", "y" * 30000)]
    plan = plan_prune(drafts, max_length=20000)
    assert [draft.media_id for draft, _ in plan.candidates] == ["M1"]
    assert [draft.media_id for draft in plan.kept] == ["M2"]
    assert "少于 20000" in plan.candidates[0][1]


def test_the_short_rule_can_be_left_out():
    drafts = [Draft("M1", "短的", "x" * 10)]
    plan = plan_prune(drafts, max_length=None, dup_rule="none")
    assert plan.candidates == []
    assert len(plan.kept) == 1


def test_min_length_marks_the_long_ones_instead():
    """反过来的口径：正文不短于上限的才是要删的那些。"""
    drafts = [Draft("M1", "短的", "x" * 10),
              Draft("M2", "长的", "y" * 30000)]
    plan = plan_prune(drafts, max_length=None, min_length=20000)
    assert [draft.media_id for draft, _ in plan.candidates] == ["M2"]
    assert "不少于 20000" in plan.candidates[0][1]


def test_both_length_rules_can_apply_at_once():
    drafts = [Draft("M1", "短的", "x" * 10),
              Draft("M2", "长的", "y" * 30000)]
    plan = plan_prune(drafts, max_length=20000, min_length=20000)
    assert {draft.media_id for draft, _ in plan.candidates} == {"M1", "M2"}


# --- 重复判据 ------------------------------------------------------------


def test_the_same_title_is_a_duplicate_and_the_newer_one_stays():
    drafts = [Draft("OLD", "深入浅出（一）", "正文", 100),
              Draft("NEW", "深入浅出（一）", "正文", 200)]
    plan = plan_prune(drafts, max_length=None, dup_rule="title")
    assert [draft.media_id for draft, _ in plan.candidates] == ["OLD"]
    assert [draft.media_id for draft in plan.kept] == ["NEW"]
    assert "重复" in plan.candidates[0][1]


def test_the_exact_rule_needs_the_same_body_as_well():
    """同标题不同正文不是重复——那是同一篇文章的两个分片。"""
    drafts = [Draft("A", "深入浅出（一）", "第一段", 100),
              Draft("B", "深入浅出（二）", "第二段", 200)]
    plan = plan_prune(drafts, max_length=None, dup_rule="exact")
    assert plan.candidates == []

    same = [Draft("A", "深入浅出", "同一份正文", 100),
            Draft("B", "深入浅出", "同一份正文", 200)]
    plan = plan_prune(same, max_length=None, dup_rule="exact")
    assert [draft.media_id for draft, _ in plan.candidates] == ["A"]


def test_a_tie_on_the_clock_is_broken_by_the_body():
    """两篇的时间一样时，留正文长的那篇——老的切法正文更短。"""
    drafts = [Draft("A", "深入浅出（一）", "短", 100),
              Draft("B", "深入浅出（一）", "长一点", 100)]
    plan = plan_prune(drafts, max_length=None, dup_rule="title")
    assert [draft.media_id for draft, _ in plan.candidates] == ["A"]


def test_the_article_rule_drops_the_parts_a_newer_split_no_longer_has():
    """旧的切法留了三个部分，新的切法只要两个——多出来的那部分要删。"""
    old = [Draft("O1", "深入浅出（一）", "本文共 3 部分，这是第 1 部分。", 100),
           Draft("O2", "深入浅出（二）", "本文共 3 部分，这是第 2 部分。", 100),
           Draft("O3", "深入浅出（三）", "本文共 3 部分，这是第 3 部分。", 100)]
    new = [Draft("N1", "深入浅出（一）", "本文共 2 部分，这是第 1 部分。", 200),
           Draft("N2", "深入浅出（二）", "本文共 2 部分，这是第 2 部分。", 200)]
    plan = plan_prune(old + new, max_length=None, dup_rule="article")
    deleted = {draft.media_id for draft, _ in plan.candidates}
    assert deleted == {"O1", "O2", "O3"}
    assert {draft.media_id for draft in plan.kept} == {"N1", "N2"}


def test_the_article_rule_keeps_the_current_split():
    drafts = [Draft("N1", "深入浅出（一）", "本文共 2 部分，这是第 1 部分。", 200),
              Draft("N2", "深入浅出（二）", "本文共 2 部分，这是第 2 部分。", 200)]
    plan = plan_prune(drafts, max_length=None, dup_rule="article")
    assert plan.candidates == []


def test_the_none_rule_keeps_everything():
    drafts = [Draft("A", "深入浅出", "正文", 100),
              Draft("B", "深入浅出", "正文", 200)]
    plan = plan_prune(drafts, max_length=None, dup_rule="none")
    assert plan.candidates == []
    assert len(plan.kept) == 2


# --- 只管分片：旧拆法的残留 vs 当前拆法的尾巴 ---------------------------


def test_part_only_leaves_the_whole_articles_alone():
    """整篇短是因为文章短，不是缺陷。"""
    drafts = [Draft("A", "一篇短文章", "x" * 100),
              Draft("B", "一篇短文章（一）", "x" * 100)]
    plan = plan_prune(drafts, max_length=20000, part_only=True, dup_rule="none")
    assert [draft.media_id for draft, _ in plan.candidates] == ["B"]
    assert [draft.media_id for draft in plan.kept] == ["A"]


def test_the_old_split_parts_all_go():
    """旧拆法留下的分片，每一个都不足上限 —— 整组清掉。"""
    drafts = [Draft("A", "深入浅出（一）", "x" * 17000, 100),
              Draft("B", "深入浅出（二）", "x" * 3000, 100)]
    plan = plan_prune(drafts, max_length=20000, part_only=True, dup_rule="none")
    assert {draft.media_id for draft, _ in plan.candidates} == {"A", "B"}


def test_the_tail_of_the_current_split_stays():
    """当前拆法的最后一段本来就短——删了文章就断尾了。"""
    drafts = [Draft("A", "深入浅出（一）", "x" * 21000, 100),
              Draft("B", "深入浅出（二）", "x" * 45000, 110),
              Draft("C", "深入浅出（三）", "x" * 11000, 120)]
    plan = plan_prune(drafts, max_length=20000, part_only=True,
                       keep_current_tail=True, dup_rule="none")
    assert plan.candidates == []
    assert len(plan.kept) == 3


def test_without_the_guard_the_current_tail_goes_too():
    """把守则去掉，字面口径就是会把尾巴一起删掉。"""
    drafts = [Draft("A", "深入浅出（一）", "x" * 21000, 100),
              Draft("C", "深入浅出（三）", "x" * 11000, 120)]
    plan = plan_prune(drafts, max_length=20000, part_only=True, dup_rule="none")
    assert [draft.media_id for draft, _ in plan.candidates] == ["C"]


def test_a_whole_article_is_never_a_tail():
    """整篇没有分片后缀，守则对它没有意义。"""
    drafts = [Draft("A", "深入浅出（一）", "x" * 21000, 100),
              Draft("B", "深入浅出", "x" * 100, 120)]
    plan = plan_prune(drafts, max_length=20000, part_only=True,
                       keep_current_tail=True, dup_rule="none")
    assert plan.candidates == []


def test_an_unknown_rule_is_refused_rather_than_guessed():
    with pytest.raises(ValueError):
        plan_prune([], dup_rule="随便什么")


def test_a_draft_that_breaks_two_rules_gets_both_reasons():
    drafts = [Draft("A", "深入浅出", "x" * 10, 100),
              Draft("B", "深入浅出", "x" * 10, 200)]
    plan = plan_prune(drafts, max_length=20000, dup_rule="title")
    reason = plan.candidates[0][1]
    assert "少于 20000" in reason
    assert "重复" in reason


# --- 客户端：带正文读整箱草稿 --------------------------------------------


class _DraftHandler(BaseHTTPRequestHandler):
    items = []
    deleted = []
    batches = []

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
        raw = self._read_body()
        path = self.path.split("?")[0]
        if path.endswith("/stable_token"):
            self._json({"access_token": "TOKEN", "expires_in": 7200})
            return
        if path.endswith("/draft/batchget"):
            payload = json.loads(raw.decode("utf-8"))
            _DraftHandler.batches.append(payload)
            offset = payload.get("offset", 0)
            count = payload.get("count", 20)
            page = _DraftHandler.items[offset:offset + count]
            self._json({"total_count": len(_DraftHandler.items), "item": page})
            return
        if path.endswith("/draft/delete"):
            payload = json.loads(raw.decode("utf-8"))
            _DraftHandler.deleted.append(payload.get("media_id"))
            self._json({"errcode": 0, "errmsg": "ok"})
            return
        self._json({"errcode": 404, "errmsg": "not found"})


@pytest.fixture
def draft_server():
    _DraftHandler.items = []
    _DraftHandler.deleted = []
    _DraftHandler.batches = []
    httpd = HTTPServer(("127.0.0.1", 0), _DraftHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()


def _client(server):
    """A client that talks to the fake server instead of WeChat."""
    return WeChatClient("appid", "secret", base_url="http://127.0.0.1:{}".format(
        server.server_address[1]))


def _item(media_id, title, content, update_time=100, url="https://growdu.cn/a/"):
    return {
        "media_id": media_id,
        "update_time": update_time,
        "content": {"news_item": [{"title": title, "content": content,
                                   "content_source_url": url}]},
    }


def test_listing_with_content_carries_the_body_back(draft_server):
    _DraftHandler.items = [_item("M1", "标题一", "<p>正文</p>", 123)]
    drafts = _client(draft_server).list_drafts(with_content=True)
    assert drafts == [{"media_id": "M1", "title": "标题一",
                       "source_url": "https://growdu.cn/a/",
                       "content": "<p>正文</p>", "update_time": 123}]
    assert "no_content" not in _DraftHandler.batches[0]


def test_listing_without_content_asks_for_no_content(draft_server):
    _DraftHandler.items = [_item("M1", "标题一", "<p>正文</p>")]
    drafts = _client(draft_server).list_drafts()
    assert drafts == [{"media_id": "M1", "title": "标题一",
                       "source_url": "https://growdu.cn/a/", "update_time": 100}]
    assert _DraftHandler.batches[0]["no_content"] == 1


def test_the_listing_carries_the_link_even_without_the_body(draft_server):
    """链接是认出一份草稿是哪一篇的唯一依据，列表不能把它省了。

    没有正文的时候接口照样给链接和时间——省掉它们，就分不出「同一篇文章
    的两份草稿」和「同一篇文章的两部分」。
    """
    _DraftHandler.items = [_item("M1", "标题一", "<p>正文</p>")]
    drafts = _client(draft_server).list_drafts()
    assert drafts[0]["source_url"] == "https://growdu.cn/a/"
    assert drafts[0]["update_time"] == 100


def test_listing_walks_every_page(draft_server):
    _DraftHandler.items = [_item("M{}".format(index), "标题{}".format(index), "正文")
                            for index in range(5)]
    drafts = _client(draft_server).list_drafts(with_content=True, page_size=2)
    assert [draft["media_id"] for draft in drafts] == [
        "M0", "M1", "M2", "M3", "M4"]


# --- 工具脚本 ------------------------------------------------------------


class _FakeClient:
    """替掉真的微信客户端：只记下谁被删了。"""

    deleted = []

    def __init__(self, appid, appsecret, *args, **kwargs):
        self.drafts = list(_FakeClient.drafts)

    def list_drafts(self, with_content=False):
        return [{"media_id": draft.media_id, "title": draft.title,
                 "content": draft.content, "update_time": draft.update_time}
                for draft in self.drafts]

    def delete_draft(self, media_id):
        _FakeClient.deleted.append(media_id)


def _install_fake(monkeypatch, drafts):
    _FakeClient.drafts = drafts
    _FakeClient.deleted = []
    monkeypatch.setattr(prune_tool, "WeChatClient", _FakeClient)
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    return _FakeClient


def _run_tool(tmp_path, *extra):
    return prune_tool.main([
        "--out-dir", str(tmp_path),
        "--secrets-file", str(tmp_path / "secrets.json"),
        *extra,
    ])


def test_the_tool_dry_run_deletes_nothing(tmp_path, monkeypatch, capsys):
    _install_fake(monkeypatch, [
        Draft("M1", "短的", "x" * 10),
        Draft("M2", "长的", "y" * 30000),
    ])
    code = _run_tool(tmp_path)
    assert code == 0
    assert _FakeClient.deleted == []
    printed = capsys.readouterr().out
    assert "计划删除 1 篇" in printed
    assert "这是预检，没有删任何东西" in printed

    report = json.loads((tmp_path / "prune-report.json").read_text(encoding="utf-8"))
    assert report["applied"] is False
    assert [item["media_id"] for item in report["candidates"]] == ["M1"]
    assert report["drafts_in_box"] == 2


def test_the_tool_only_deletes_what_the_plan_says(tmp_path, monkeypatch):
    _install_fake(monkeypatch, [
        Draft("M1", "短的", "x" * 10),
        Draft("M2", "长的", "y" * 30000),
        Draft("M3", "重复", "x" * 30000, 200),
        Draft("M4", "重复", "x" * 30000, 100),
    ])
    code = _run_tool(tmp_path, "--apply", "--dup-rule", "title")
    assert code == 0
    assert sorted(_FakeClient.deleted) == ["M1", "M4"]

    report = json.loads((tmp_path / "prune-report.json").read_text(encoding="utf-8"))
    assert report["applied"] is True
    assert [item["media_id"] for item in report["deleted"]] == ["M1", "M4"]


def test_the_tool_reports_the_length_distribution(tmp_path, monkeypatch, capsys):
    _install_fake(monkeypatch, [
        Draft("M1", "很短", "x" * 100),
        Draft("M2", "很长", "y" * 30000),
    ])
    _run_tool(tmp_path)
    printed = capsys.readouterr().out
    assert "<2000" in printed
    assert ">20000" in printed


def test_the_tool_says_so_when_it_has_no_credentials(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("WX_APPID", raising=False)
    monkeypatch.delenv("WX_APPSECRET", raising=False)
    code = _run_tool(tmp_path)
    assert code == 2
    assert "缺少凭据" in capsys.readouterr().err


def test_the_tool_only_deletes_the_stale_split(tmp_path, monkeypatch):
    """只清旧拆法的残留：整篇短文章不动，当前拆法的结尾也留着。"""
    _install_fake(monkeypatch, [
        Draft("M1", "短整篇", "x" * 100, 100),
        Draft("M2", "长文（一）", "x" * 21000, 100),
        Draft("M3", "长文（二）", "x" * 11000, 110),
        Draft("M4", "旧文（一）", "x" * 100, 120),
    ])
    code = _run_tool(tmp_path, "--apply", "--part-only", "--keep-current-tail",
                     "--dup-rule", "none")
    assert code == 0
    assert _FakeClient.deleted == ["M4"]


def test_an_ip_that_is_not_allowed_is_translated_into_an_actionable_line():
    """出口 IP 不在白名单是最常见的一条，且报错里带着微信看到的 IP。"""
    error = WeChatError(40164, "invalid ip 171.213.162.214 not in whitelist",
                        "/cgi-bin/draft/batchget")
    message = prune_tool.explain(error)
    assert "171.213.162.214" in message
    assert "IP 白名单" in message


def test_other_errors_are_passed_through():
    error = WeChatError(45003, "title too long", "/cgi-bin/draft/add")
    assert "45003" in prune_tool.explain(error)


def test_the_tool_stops_with_the_ip_hint_when_the_box_cannot_be_read(
        tmp_path, monkeypatch, capsys):
    class _NotAllowed(_FakeClient):
        def list_drafts(self, with_content=False):
            raise WeChatError(40164, "invalid ip 171.213.162.214 not in whitelist",
                              "/cgi-bin/draft/batchget")

    _FakeClient.drafts = []
    _FakeClient.deleted = []
    monkeypatch.setattr(prune_tool, "WeChatClient", _NotAllowed)
    monkeypatch.setenv("WX_APPID", "appid")
    monkeypatch.setenv("WX_APPSECRET", "secret")
    code = _run_tool(tmp_path)
    assert code == 3
    assert "171.213.162.214" in capsys.readouterr().err
    assert _FakeClient.deleted == []
