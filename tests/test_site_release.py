"""Exercise local release and mocked HTTP checks. No live calls or private inputs."""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("release", REPO / "tools/site-release.py")
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)
VERSION = "a" * 40 + "-21-2"


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("_config.yml").write_text("url: old\nroot: /old/\n")
    Path("source/.well-known").mkdir(parents=True)
    Path("source/.well-known/vercount-verify-sample.txt").write_text("test")
    Path("source/sw.js").write_bytes((REPO / "source/sw.js").read_bytes())
    public = Path("public")
    public.mkdir()
    (public / "index.html").write_text("<head></head><body>home</body>")
    for name in ("atom.xml", "sitemap.xml"):
        (public / name).write_text("<x>a&amp;b&c</x>")
    return public


@pytest.mark.parametrize("target,url,root", [("primary", "https://growdu.cn", "/"),
                                              ("mirror", "https://growdu.github.io/blog", "/blog/")])
def test_release_rewrites_mount_stamps_cache_and_repairs_xml(site, target, url, root):
    release.configure(target)
    assert yaml.safe_load(Path("_config.yml").read_text()) == {"url": url, "root": root}
    release.finalize(target, VERSION)
    sw = (site / "sw.js").read_text()
    assert "__SW_CACHE_NAME__" not in sw and f"const CACHE='blog-v{VERSION}'" in sw
    assert f'<meta name="blog-release" content="{VERSION}">' in (site / "index.html").read_text()
    assert (site / ".well-known/vercount-verify-sample.txt").is_file() == (target == "primary")
    for name in ("atom.xml", "sitemap.xml"):
        assert ET.parse(site / name).getroot().text == "a&b&c"


def test_no_silent_stale_cache_or_invalid_xml(site):
    Path("source/sw.js").write_text("const CACHE='old';")
    with pytest.raises(ValueError):
        release.finalize("mirror", VERSION)
    Path("source/sw.js").write_text("const CACHE='__SW_CACHE_NAME__';")
    (site / "atom.xml").write_text("<broken>")
    with pytest.raises(ET.ParseError):
        release.finalize("mirror", VERSION)


@pytest.mark.parametrize("name", ["vip/index.html", "vip-service-data/foo", "x/quiz.json", "content-key",
                                  "x/pay.json", "x/afdian.json", "x/vvip.json", "x/.git/config", "x/.env"])
def test_public_upload_rejects_private_files(site, name):
    (site / name).parent.mkdir(exist_ok=True, parents=True)
    (site / name).touch()
    with pytest.raises(ValueError):
        release.finalize("primary", VERSION)


def test_public_upload_blocks_symlinks_but_allows_vip_artwork(site):
    (site / "images/vip").mkdir(parents=True)
    release.check_public()
    (site / "external").symlink_to(Path.cwd() / "source")
    with pytest.raises(ValueError):
        release.check_public()


def test_vip_uses_active_service_key_and_only_outputs_encrypted_body(site, monkeypatch):
    # Entirely synthetic private tree and disposable key inside pytest tmp_path.
    private = Path(".private-vip")
    (private / "series/test").mkdir(parents=True)
    (private / "series/test/index.md").write_text("# Demo\n\nNONPUBLIC_FIXTURE", encoding="utf-8")
    key = os.urandom(32)
    (private / "content-key").write_text(key.hex() + "\n")
    for pin in ("", "invalid"):
        monkeypatch.setenv("VIP_ACTIVE_KEY_SHA256", pin)
        with pytest.raises(SystemExit):
            release.check_key()
    monkeypatch.setenv("VIP_ACTIVE_KEY_SHA256", hashlib.sha256(key).hexdigest())
    release.check_key()
    for i in range(3):
        folder = site / f"2026/10/10/source-tracks/topic/{i}"
        folder.mkdir(parents=True)
        (folder / "index.html").write_text('<div id="articleContent"></div><div class="tag_share"></div>')
    subprocess.run([sys.executable, str(REPO / "tools/build-vip.py"), "--vip-dir", str(private),
                    "--out", "public/vip"], check=True)
    release.check_vip()
    page = site / "vip/read/series/test/index.html"
    assert "NONPUBLIC_FIXTURE" not in page.read_text(encoding="utf-8")
    page.write_text(key.hex())
    with pytest.raises(ValueError, match="sensitive marker"):
        release.check_vip()
    page.write_text("plain")
    with pytest.raises(ValueError, match="encrypted"):
        release.check_vip()


@pytest.mark.parametrize("target,root", [("primary", "/"), ("mirror", "/blog/")])
def test_probes_check_version_and_distinguish_real_404_from_soft_error(target, root, monkeypatch):
    base = release.SITES[target][0] + "/"
    responses = {
        "": (200, f'<meta name="blog-release" content="{VERSION}"><a href="{root}learning/">'),
        "sw.js": (200, f"const CACHE='blog-v{VERSION}'"),
        "learning/": (200, f'<a href="{root}journey/">'),
        "labs/": (200, 'id="lab-hub"'), "study/": (200, 'id="study-home"'),
        "search-index.json": (200, '{"documentCount":900}'),
        "404.html": (200, "<h1>404"), f"not-found-{VERSION}/": (404, "<h1>404"),
    }
    if target == "primary":
        responses["vip/"] = (200, 'id="vip-story-content"')
    seen = set()

    def get(url):
        assert url.startswith(base) and url.endswith("?release=" + VERSION)
        route = url[len(base):].split("?")[0]
        seen.add(route)
        status, text = responses[route]
        return status, text.encode()

    monkeypatch.setattr(release, "get", get)
    release.probe(target, VERSION)
    assert seen == responses.keys()
    for route in ("sw.js", "", f"not-found-{VERSION}/", "learning/"):
        saved = responses[route]
        responses[route] = (200, saved[1].replace(VERSION, "stale").replace("journey/", "wrong/"))
        with pytest.raises(ValueError):
            release.probe(target, VERSION)
        responses[route] = saved


def test_no_client_credentials_and_existing_issue_hash_on_both_sites():
    config = yaml.safe_load((REPO / "_config.matery.yml").read_text(encoding="utf-8"))
    assert config["gitalk"] == {"enable": True, "repo": "blog", "owner": "growdu"}
    assert "gitalk_pages" not in config
    partials = REPO / "themes/matery/layout/_partial"
    for path in (partials / "gitalk.ejs", partials / "gitalk-card.ejs", REPO / "tools/patch-theme.py",
                 *sorted((REPO / ".github/workflows").glob("*.yml"))):
        text = path.read_text(encoding="utf-8").lower()
        assert all(token not in text for token in ["clientsecret", "client_secret", "new gitalk(", "gitalk.min.js"])
    assert "gitalk" not in json.loads((REPO / "package.json").read_text())["dependencies"]
    legacy = (partials / "gitalk.ejs").read_text()
    assert "date(page.date, 'YYYY-MM-DDTHH-mm-ss')" in legacy and "label:Gitalk label:" in legacy
    script = """
const ejs = require('ejs'), fs = require('fs');
const template = fs.readFileSync('themes/matery/layout/_partial/gitalk-card.ejs', 'utf8');
for (const root of ['/', '/blog/']) {
  const html = ejs.render(template, {theme: JSON.parse(process.argv[1]), config: {root},
    page: {path: '2026/10/01/中文/', title: 'title"><script>'}});
  console.log(html);
}
"""
    proc = subprocess.run(["node", "-e", script, json.dumps({"gitalk": config["gitalk"]})],
                          cwd=REPO, check=True, capture_output=True, text=True)
    assert proc.stdout.count('data-gitalk-id="p2143757962"') == 2
    assert proc.stdout.count('https://github.com/growdu/blog/issues?q=is%3Aissue%20label%3AGitalk%20label%3Ap2143757962') == 2
    assert "<script" not in proc.stdout


@pytest.mark.parametrize("listing_ok", [True, False])
def test_issue_writer_preserves_closed_discussions_and_fails_on_partial_listing(tmp_path, listing_ok):
    for i, label in enumerate(("p42", "p80", "p80")):
        folder = tmp_path / "public" / str(i)
        folder.mkdir(parents=True)
        (folder / "index.html").write_text(f'<div data-gitalk-id="{label}" data-gitalk-title="Title"></div>')
    # Replace fetch before loading the actual CLI. Never contact GitHub or pass real credentials.
    script = """
global.fetch = async function(url, opts) {
  if (opts.method === 'POST') {
    console.log('CREATE', opts.body);
    return {ok: true, json: async function() {return {};}};
  }
  if (!url.includes('labels=Gitalk&state=all')) throw new Error('missing closed issues');
  if (url.endsWith('page=1')) {
    const known = {state:'closed', labels:[{name:'p42'}]};
    return {ok:true, json:async function() {return Array(100).fill(known);}};
  }
  return {ok: process.argv[2] === 'True', status:403, json:async function() {return [];}};
};
require(process.argv[1]);
"""
    result = subprocess.run(["node", "-e", script, str(REPO / "tools/init-gitalk-issues.js"), str(listing_ok)],
                            cwd=tmp_path, env={"PATH": os.environ["PATH"], "GITHUB_TOKEN": "fixture"},
                            capture_output=True, text=True)
    assert result.returncode == (0 if listing_ok else 1), result.stderr
    assert result.stdout.count("CREATE ") == int(listing_ok)
    if listing_ok:
        assert '"labels":["p80","Gitalk","Comment"]' in result.stdout
        assert '"body":"Read at: https://growdu.cn/1/"' in result.stdout
