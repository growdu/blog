"""精华系列（vip/）的边界守卫。

**为什么要有这条测试**
--------------------
精华系列是付费内容，母稿住在私有仓（``growduai/vip``），公开仓只该有
守卫与构建工具。设计正本 ``design/精华系列与付费解锁设计.md``。
这里钉的是五类「不许发生」：

1. 公开仓的 git 里出现任何 ``vip/`` 路径（母稿或密钥泄露到 GitHub）；
2. ``vip/`` 混进公开语料的任何台账/索引（learning-path、journey、
   知识树、审校台账、date-overrides、search 索引全都不认它）；
3. ``build-vip`` 静默跳过（私有仓没检出时要显式失败）；
4. 构建产物不确定（同输入同字节是封装与排查的地基）；
5. M2 的解锁机械失灵：正文没加密、寻宝入口多注/漏注/不可复现、
   解锁中心丢入口守卫（拍板 #1：入口只有公开文章的徽标）。

多数检查直接读入库的事实（.gitignore、package.json），fixture 类的
检查在临时目录里跑真实构建。
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

_ARTICLE_MD = ("---\ntitle: \"试读占位\"\ndescription: \"一篇占位文\"\n---\n\n"
               "# 试读占位\n\n正文段落。\n\n```c\nint main(void){return 0;}\n```\n")
_INDEX_MD = "---\ntitle: \"精华系列\"\ndescription: \"占位\"\n---\n\n# 精华系列\n\n引言。\n"

_ARTICLE_PAGE = ("<!DOCTYPE html><html><head><title>t</title></head><body>"
                 "<div id=\"articleContent\"><p>正文</p></div>"
                 "<div class=\"tag_share\" style=\"display: block;\"></div>"
                 "</body></html>")


def _load_build_vip():
    tool = REPO / "tools" / "build-vip.py"
    spec = importlib.util.spec_from_file_location("build_vip", tool)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_vip_fixture(root: Path, *, with_key=True) -> Path:
    """最小可用私有仓树：_index + 一篇文章 +（可选）内容密钥 + vvip 配置。"""
    vip = root / "vip"
    art_dir = vip / "demo-first-steps" / "hello-vip"
    art_dir.mkdir(parents=True)
    (vip / "_index.md").write_text(_INDEX_MD, encoding="utf-8")
    (art_dir / "index.md").write_text(_ARTICLE_MD, encoding="utf-8")
    if with_key:
        (vip / "content-key").write_text("ab" * 32 + "\n", encoding="utf-8")
    (vip / "vvip.json").write_text(json.dumps(
        {"enabled": True, "org": "growduai", "name": "工程项目开发"}),
        encoding="utf-8")
    return vip


def _make_site_fixture(root: Path, n_articles=3, name="site") -> Path:
    """最小公开站点树：n 篇文章页 + 1 个不含锚点的非文章页。"""
    site = root / name
    for i in range(n_articles):
        d = site / "2026" / "12" / str(10 + i) / "source-tracks" / "x" / "p{}".format(i)
        d.mkdir(parents=True)
        (d / "index.html").write_text(_ARTICLE_PAGE, encoding="utf-8")
    other = site / "2026" / "12" / "09" / "source-tracks" / "x" / "not-article"
    other.mkdir(parents=True)
    (other / "index.html").write_text("<html><body>没有锚点的页面</body></html>",
                                      encoding="utf-8")
    return site


def _git_ls_files():
    out = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True,
                         text=True, check=True)
    return out.stdout.splitlines()


def test_public_repo_tracks_no_vip_paths():
    """公开仓的 git 里不许有任何 vip/ 路径——母稿与密钥只住私有仓。

    ``.gitignore`` 的 ``/vip/`` 是第一道闸（本机检出在 ./vip，嵌套仓对
    公开仓不可见）；这条测试是第二道：真被 ``git add -f`` 之类绕进去，
    推送前当场红。content-key 同罪——它比母稿更不该外泄。
    """
    leaked = [p for p in _git_ls_files()
              if p == "vip" or p.startswith("vip/") or p.startswith("vip-sealed/")]
    assert not leaked, (
        "公开仓跟踪了精华母稿/密钥：{} —— 它们只住私有仓 growduai/vip，"
        "从 index 里撤掉（git rm --cached），别把付费内容发上 GitHub".format(leaked))
    gitignore = (REPO / ".gitignore").read_text(encoding="utf-8")
    assert "/vip/" in gitignore, (
        ".gitignore 没有 /vip/ —— 私有仓检出目录没了 git 层的护栏")


def test_vip_never_enters_public_corpus():
    """vip 不混进公开语料：sync 产物与台账工具都不认它。"""
    tracked = _git_ls_files()
    vip_tracked = [p for p in tracked if p.startswith("review/") and "vip" in p]
    assert not vip_tracked, (
        "review/ 台账里出现了 vip 相关文件：{} —— 台账只管公开语料".format(vip_tracked))

    posts = REPO / "source" / "_posts"
    if posts.is_dir():
        leaked = [str(p.relative_to(posts)) for p in posts.rglob("*")
                  if "vip" in p.relative_to(posts).parts]
        assert not leaked, (
            "sync 产物里混进了 vip 内容：{} —— 公开语料构建链扫到了不该"
            "扫的目录".format(leaked))


def test_locked_page_hides_plaintext_and_key(tmp_path):
    """M3：正文密文进页面，**内容密钥不进页面**——解密密钥由服务下发。"""
    root = tmp_path
    vip = _make_vip_fixture(root)
    mod = _load_build_vip()
    out = root / "out"
    rc = mod.main(["--vip-dir", str(vip), "--out", str(out),
                   "--site-dir", str(root / "site"), "--no-badge"])
    assert rc == 0, "构建失败"

    page = (out / "read" / "demo-first-steps" / "hello-vip" / "index.html")
    text = page.read_text(encoding="utf-8")
    assert "正文段落" not in text, "明文正文出现在页面里——加密没生效"
    assert "ab" * 32 not in text and "AAAA" not in text.replace(
        "AAAAA", ""), "内容密钥（hex/b64）出现在页面里——M3 不许密钥进 bundle"
    assert "_unlock/key" in text, "页面没有凭 token 换密钥的逻辑"
    assert "AES-GCM" in text and "localStorage" in text, "解密脚本缺失"
    assert mod.VIP_TOKEN in text, "页面没绑服务端凭证的 localStorage 键"
    assert mod.VIP_WM in text, "水印逻辑缺失——泄露文本将无法溯源"
    assert 'content="noindex"' in text, "阅读页没有 noindex——空壳页会进索引"

    landing = (out / "index.html").read_text(encoding="utf-8")
    assert "试读占位" in landing, "落地页没列出文章标题（橱窗缺货）"
    assert "vvip-card" in landing and "工程项目开发" in landing, \
        "落地页没有 vvip 卡片——第二层产品在 vip 文档里没露出"
    reading_note = text
    assert "VVIP" in reading_note, "阅读页没有 vvip 提示——第二层在 vip 文档里没露出"


def test_encrypt_decrypt_round_trip(tmp_path):
    """AES-GCM 加解密往返一致——页面里的解密 JS 依赖的就是这个性质。"""
    mod = _load_build_vip()
    key = bytes(range(32))
    ct, iv = mod.encrypt_body("<p>正文段落。</p>", key)
    assert "正文段落" not in ct, "密文里居然有明文片段"
    assert mod.decrypt_body(ct, iv, key) == "<p>正文段落。</p>"


def test_unlock_center_calls_service_and_keeps_entry_guard(tmp_path):
    """解锁中心（M3）：答案不进页面；题目/判分走服务；入口守卫在场。"""
    root = tmp_path
    vip = _make_vip_fixture(root)
    mod = _load_build_vip()
    out = root / "out"
    rc = mod.main(["--vip-dir", str(vip), "--out", str(out),
                   "--site-dir", str(root / "site"), "--no-badge"])
    assert rc == 0

    page = (out / "unlock" / "index.html").read_text(encoding="utf-8")
    assert '"answer"' not in page, "答案出现在解锁中心页面里——M3 不许"
    assert "fetch('/_unlock/quiz')" in page, "页面没从服务出题"
    assert "fetch('/_unlock/answer'" in page, "页面没把判分交给服务"
    assert "location.search" in page and "get('from')" in page, \
        "入口守卫丢了——没带 ?from 就不该放行答题（拍板 #1）"
    assert mod.VIP_TOKEN in page and mod.VIP_KEY in page, \
        "答题通过后没有写服务端凭证与密钥"
    assert "s-guard" in page and "s-down" in page, (
        "没有守卫屏/服务不可用屏——直达该劝返、服务挂了该兜底")
    # M4'：支付屏为收款码直付——申报/查询端点在场，凭证分 sessionStorage
    # （付款通道只活本次会话）与 localStorage（答题直通，未启用支付时）两路
    assert "s-pay" in page and "payment_required" in page, \
        "没有支付屏——资格闸分支丢了"
    assert "/_unlock/pay/claim" in page and "/_unlock/pay/check" in page, \
        "收款码申报/查询的端点调用丢了"
    assert "/medias/reward/weixin.jpg" in page and "/medias/reward/zhifubao.jpg" in page, \
        "收款码图没上支付屏"
    assert "sessionStorage" in page, "支付凭证没进 sessionStorage——不是「本次可看」"


def test_badge_injected_exactly_once_and_deterministic(tmp_path):
    """寻宝入口：恰好一篇、非文章页不动、同期复现同篇。"""
    root = tmp_path
    vip = _make_vip_fixture(root)
    site = _make_site_fixture(root)
    mod = _load_build_vip()
    rc = mod.main(["--vip-dir", str(vip), "--out", str(root / "out"),
                   "--site-dir", str(site), "--period", "2026-W50"])
    assert rc == 0

    gated = [p for p in site.rglob("index.html")
             if 'id="vip-gate"' in p.read_text(encoding="utf-8")]
    assert len(gated) == 1, "隐藏入口必须恰好一篇（当前 {} 篇）".format(len(gated))
    clean = (site / "2026" / "12" / "09" / "source-tracks" / "x" / "not-article"
             / "index.html").read_text(encoding="utf-8")
    assert "vip-gate" not in clean, "非文章页被注入了"

    # 徽标本体：钥匙剑 SVG + 旋转动画 + 跳转链接（回归即红）
    badge_page = gated[0].read_text(encoding="utf-8")
    assert "vipgateSpin" in badge_page, "钥匙剑的旋转动画丢了"
    assert "/vip/unlock/?from=" in badge_page, "徽标跳解锁中心的链接丢了"

    # 注入清单（运维可见性）：期号/池子/命中三件套落进 gate.json
    gate = json.loads((root / "out" / "gate.json").read_text(encoding="utf-8"))
    assert gate["period"] == "2026-W50" and gate["pool_size"] == 3, gate
    assert gate["target"].endswith("index.html"), gate

    # 同期同池复现同篇：重跑一遍（新 site 副本），命中的必须是同一篇。
    site2 = _make_site_fixture(tmp_path / "r2")
    mod.main(["--vip-dir", str(vip), "--out", str(tmp_path / "out2"),
              "--site-dir", str(site2), "--period", "2026-W50"])
    gated2 = [str(p.relative_to(site2)) for p in site2.rglob("index.html")
              if 'id="vip-gate"' in p.read_text(encoding="utf-8")]
    assert gated2 == [str(gated[0].relative_to(site))], "同期两次命中不同篇"


def test_badge_rotates_across_periods(tmp_path):
    """换期换藏点：多期里至少出现两个不同命中（确定性轮换的性质）。"""
    root = tmp_path
    vip = _make_vip_fixture(root, with_key=False)
    mod = _load_build_vip()
    pool = ["2026/12/{}/source-tracks/x/p{}/index.html".format(10 + i, i)
            for i in range(3)]
    picks = {mod.pick_article_for_period(pool, "2026-W{:02d}".format(w))
             for w in range(1, 41)}
    assert len(picks) >= 2, "40 个期号全是同一篇——轮换死了"


def test_build_vip_is_deterministic(tmp_path):
    """同输入同字节：跑两次 diff 为空（含密文——密钥固定即密文固定）。"""
    root = tmp_path
    vip = _make_vip_fixture(root)
    _make_site_fixture(root, name="site1")
    _make_site_fixture(root, name="site2")
    mod = _load_build_vip()
    args = ["--vip-dir", str(vip), "--out", str(root / "out{}"),
            "--site-dir", str(root / "site{}"), "--period", "2026-W50"]
    mod.main([a.replace("{}", "1") for a in args])
    mod.main([a.replace("{}", "2") for a in args])
    files1 = sorted(str(p.relative_to(root / "out1"))
                    for p in (root / "out1").rglob("*") if p.is_file())
    files2 = sorted(str(p.relative_to(root / "out2"))
                    for p in (root / "out2").rglob("*") if p.is_file())
    assert files1 == files2, "两次构建的文件清单不一致"
    for rel in files1:
        a = (root / "out1" / rel).read_bytes()
        b = (root / "out2" / rel).read_bytes()
        assert a == b, "两次构建字节不一致：{}".format(rel)
    g1 = [str(p.relative_to(root / "site1")) for p in
          (root / "site1").rglob("index.html")
          if 'id="vip-gate"' in p.read_text(encoding="utf-8")]
    g2 = [str(p.relative_to(root / "site2")) for p in
          (root / "site2").rglob("index.html")
          if 'id="vip-gate"' in p.read_text(encoding="utf-8")]
    assert g1 == g2 and len(g1) == 1, "寻宝注入不确定或不止一篇"


def test_build_vip_fails_loudly_without_private_checkout(tmp_path, capsys):
    """私有仓没检出时必须显式失败（返回码 2），不许静默跳过。"""
    mod = _load_build_vip()
    rc = mod.main(["--vip-dir", str(tmp_path / "不存在的vip"),
                   "--out", str(tmp_path / "out")])
    assert rc == 2, "返回码应是 2（用法/环境错），实际 {}".format(rc)
    assert "不静默跳过" in capsys.readouterr().out, (
        "报错文案里没有指引（怎么把私有仓检出回来）——排障的人会骂")


def test_build_vip_fails_loudly_without_content_key(tmp_path):
    """内容密钥缺失也必须显式失败——没有密钥就上不了锁，不能明文上线。"""
    import pytest
    root = tmp_path
    vip = _make_vip_fixture(root, with_key=False)
    mod = _load_build_vip()
    with pytest.raises(SystemExit) as exc:
        mod.main(["--vip-dir", str(vip), "--out", str(root / "out"),
                  "--site-dir", str(root / "site"), "--no-badge"])
    assert "--gen-key" in str(exc.value), (
        "报错没有指引生成密钥的方法——排障的人会骂")
