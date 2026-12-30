#!/usr/bin/env python3
"""量出站点里**渲染不出来**的 mermaid 图，并给出原因。

**为什么要有这个工具**：mermaid 解析失败的图在页面上不是报错，而是被
``layout.ejs`` 换成一行「⚠ 此图语法错误，未能渲染」——从页面截图上看，
那只是一块空白的提示框，不点开源码根本不知道原来画的是什么。
于是「图坏了」这件事在站点上一直是隐形的。

**怎么量的**：把构建产物 ``public/**/*.html`` 里所有
``<div class="mermaid">`` 的源码收集起来（去重），在一个 headless Chrome
里逐张调用 **站点自己用的那个** ``mermaid.render()``（不是 parse——
render 才是真正画出 SVG 的那条路径；parse 只查语法，查不出布局期的错误，
比如 gantt 的 ``Invalid date``）。渲不出来的就是坏图。

**怎么用**：

    npx hexo generate          # 先构建产物
    python3 tools/check-mermaid.py                # 报告（退出码 1 = 有坏图）
    python3 tools/check-mermaid.py --list         # 逐条列出（含所在页面）
    python3 tools/check-mermaid.py --json out.json
    python3 tools/check-mermaid.py --docs --json before.json  # 不用构建，直接读知识树及 node_modules
    python3 tools/check-mermaid.py --docs --baseline before.json --json after.json

指纹按去重后的源码 SHA-256 对齐；比较 SVG 的可见标签（忽略排版空白、
顺序和随机 ID），不受文章行号、实验链接影响。新增、删除、标签变化都会
使 --baseline 失败，确认差异后才能用新的全绿报告作基线。无论是否给基线，
前导下划线标识符消失都报错。图的边和几何布局仍需人工复核。

**依赖**：本机有 ``google-chrome``（或 ``chromium``）和 ``websocket-client``。
``--docs`` 另需 PyYAML 和本站 npm 依赖；不会运行 sync 或 generate。
``--json`` 生成的全绿报告可用来重验当时的图表指纹（见 tests/test_mermaid_semantics.py）。
"""

from __future__ import annotations

import argparse
import errno
import functools
import hashlib
import html as htmllib
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections import Counter, OrderedDict
from pathlib import Path

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUBLIC = os.path.join(REPO, "public")

MERMAID_DIV = re.compile(r'<div class="mermaid"[^>]*>([\s\S]*?)</div>')


def find_chrome() -> str | None:
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        path = shutil.which(name)
        if path:
            return path
    return None


def collect_sources(public_dir: str) -> OrderedDict:
    """收集产物里所有 mermaid 源码 -> 出现过的页面列表。"""
    sources: OrderedDict = OrderedDict()
    for root, _dirs, files in os.walk(public_dir):
        for f in files:
            if not f.endswith(".html"):
                continue
            path = os.path.join(root, f)
            try:
                text = open(path, encoding="utf-8").read()
            except (OSError, UnicodeDecodeError):
                continue
            for m in MERMAID_DIV.finditer(text):
                src = htmllib.unescape(m.group(1)).strip()
                sources.setdefault(src, []).append(os.path.relpath(path, public_dir))
    return sources


# 与 scripts/mermaid.js 的 before_post_render 一致；这里还没有经过 HTML 转义。
FENCE = re.compile(r'```mermaid[ \t]*\r?\n(.*?)```', re.S)
IDENTIFIER = re.compile(r'(?<![A-Za-z0-9_])_+[A-Za-z][A-Za-z0-9_]*')


def collect_docs(repo: Path) -> OrderedDict:
    sources = OrderedDict()
    for index in sorted((repo / 'data/knowledge/content/documents').glob('*.json')):
        for item in json.loads(index.read_text(encoding='utf-8'))['items']:
            path = item['source']
            text = (repo / path).read_text(encoding='utf-8')
            for n, match in enumerate(FENCE.finditer(text), 1):
                sources.setdefault(match[1].strip(), []).append(f'{path}#{n}')
    return sources


def docs_boot(repo: Path, directory: Path):
    """只托管本机安装的 Mermaid 及空白引导页，不发布仓库目录。"""
    import yaml

    dist = repo / 'node_modules/mermaid'
    js = dist / 'dist/mermaid.min.js'
    if not js.is_file():
        raise SystemExit('找不到 %s，先安装 npm 依赖' % js)
    (directory / js.name).symlink_to(js)
    opts = yaml.safe_load((repo / '_config.matery.yml').read_text(encoding='utf-8'))['mermaid']['options']
    config = {'startOnLoad': False, 'theme': opts['theme']}
    for kind, names in [('flowchart', ('nodeSpacing', 'rankSpacing', 'padding', 'wrappingWidth')),
                        ('sequence', ('diagramMarginX', 'actorMargin', 'boxMargin'))]:
        config[kind] = {'useMaxWidth': True, **{name: opts[name] for name in names}}
    (directory / 'index.html').write_text(
        '<!doctype html><meta charset=utf-8><script src="mermaid.min.js"></script>'
        '<script>mermaid.initialize(%s)</script>' % json.dumps(config), encoding='utf-8')
    return json.loads((dist / 'package.json').read_text(encoding='utf-8'))['version']


def missing_identifiers(src: str, labels: list[str]) -> list[str]:
    # 只认完整标识符，_txc_finish_io 不能代替 _txc_finish；一处丢失也要报。
    code = '\n'.join(line for line in src.splitlines() if not line.lstrip().startswith('%%'))
    expected = Counter(IDENTIFIER.findall(code))
    actual = Counter(IDENTIFIER.findall('\n'.join(labels)))
    return sorted((expected - actual).elements())


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def compare_baseline(previous: dict, current: dict) -> dict:
    old = previous.get('fingerprints', {})
    if (not old or previous.get('bad') != [] or previous.get('total') != len(old)
            or previous.get('ok') != len(old) or any(not row.get('labels') for row in old.values())):
        raise ValueError('基线必须是完整、无失败且带标签指纹的检查报告')
    return {
        'added': sorted(current.keys() - old.keys()),
        'removed': sorted(old.keys() - current.keys()),
        'changed': sorted(k for k in old.keys() & current.keys() if old[k]['labels'] != current[k]['labels']),
    }


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


def serve(directory: str):
    """把目录起在一个随机端口上，返回 (base_url, shutdown)。"""
    handler = functools.partial(QuietHandler, directory=directory)
    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def shutdown():
        httpd.shutdown()
        httpd.server_close()

    return 'http://127.0.0.1:%d' % httpd.server_port, shutdown


class Chrome:
    """一个 headless Chrome + 一条 CDP 连接。"""

    def __init__(self, port: int = 0):
        self.port = port
        self.proc = None
        self.ws = None
        self._id = 0

    def __enter__(self):
        binary = find_chrome()
        if not binary:
            raise SystemExit(
                "找不到 Chrome（本机需要 google-chrome 或 chromium）。"
                "这个工具用 headless Chrome 跑站点自己的 mermaid。"
            )
        self.profile = tempfile.TemporaryDirectory(prefix='check-mermaid-')
        try:
            self.proc = subprocess.Popen(
                [binary, '--headless=new', '--disable-gpu', '--no-sandbox',
                 '--remote-debugging-port=%d' % self.port,
                 '--user-data-dir=' + self.profile.name, 'about:blank'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._connect()
            return self
        except BaseException:
            self.__exit__()
            raise

    def _connect(self):
        import websocket

        if not self.port:
            active = Path(self.profile.name) / 'DevToolsActivePort'
            for _ in range(150):
                if active.is_file() and active.stat().st_size:
                    self.port = int(active.read_text().splitlines()[0])
                    break
                time.sleep(0.1)
            else:
                raise SystemExit('Chrome 未启动调试端口')
        else:
            time.sleep(4)

        tabs = json.load(urllib.request.urlopen(
            "http://127.0.0.1:%d/json/list" % self.port))
        pages = [t for t in tabs if t.get("type") == "page"]
        if not pages:
            raise SystemExit("Chrome 起来了，但没有可用的标签页")
        # suppress_origin=True 是必须的：Chrome 会拒绝带 Origin 头的 websocket。
        self.ws = websocket.create_connection(
            pages[0]["webSocketDebuggerUrl"], timeout=180, suppress_origin=True)
        self.cmd("Page.enable")
        self.cmd("Runtime.enable")
        # Only load local resources, not counters or external widgets on the boot page.
        self.cmd("Network.enable")
        self.cmd("Network.setBlockedURLs", {"urls": ["https://*"]})

    def __exit__(self, *_exc):
        try:
            if self.ws:
                self.ws.close()
        finally:
            if self.proc:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
            # Chrome 子进程偶尔在主进程退出后才写完 Default/，只重试目录非空。
            for attempt in range(5):
                try:
                    self.profile.cleanup()
                    break
                except OSError as exc:
                    if exc.errno != errno.ENOTEMPTY or attempt == 4:
                        raise
                    time.sleep(0.1 * 2**attempt)

    def cmd(self, method, params=None):
        self._id += 1
        self.ws.send(json.dumps({"id": self._id, "method": method,
                                 "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self._id:
                return msg.get("result")

    def eval(self, expr):
        res = self.cmd("Runtime.evaluate", {"expression": expr, "returnByValue": True})
        return (res or {}).get("result", {}).get("value")


def render_all(chrome: Chrome, sources: list[str], boot_url: str, timeout_s: int):
    """逐张 mermaid.render()，返回计数、失败列表和按序号索引的 SVG 标签。"""
    chrome.cmd("Page.navigate", {"url": boot_url})
    # 「mermaid 到位了」必须验到 render 这个函数本身。
    #
    # 曾经的写法是 `if chrome.eval("typeof window.mermaid"):`——但 eval 回的
    # 是**字符串**，"undefined" 也是非空串，在 Python 里是真值，于是等待逻辑
    # 第一轮就「通过」了。mermaid 其实压根没加载（产物里缺 mermaid.min.js），
    # 工具照样往下跑，render 抛异常、循环卡死，最后报「渲染成功 0　渲染失败 0」——
    # 一份**假的全清**。缺图和坏图，长得一模一样。
    #
    # 所以这里要的是布尔，而且必须问到 render：
    # mermaid 没加载 / 加载了但没有 render / 版本不对，三种都算没到位。
    for _ in range(60):
        time.sleep(1)
        if chrome.eval(
            "(typeof window.mermaid === 'object' && window.mermaid !== null "
            "&& typeof window.mermaid.render === 'function')"
        ):
            break
    else:
        raise SystemExit(
            "mermaid 没加载起来——%s 打开后页面里应当有 .mermaid 容器，"
            "且 /lib/mermaid/mermaid.min.js 能下载到"
            "（产物里没有它？先跑 tools/copy-vendor.py 再 npx hexo generate）"
            % boot_url)

    boot = """(async function(list){
  const r = window.__r = {done:false, ok:0, bad:[], labels:{}, settled:0};
  for (let i=0; i<list.length; i++) {
    try {
      const {svg} = await window.mermaid.render('scan-' + i, list[i]);
      // 不读整串 SVG：id、style 和无障碍描述里可能仍留着被吞掉的原文。
      const template = document.createElement('template');
      template.innerHTML = svg;
      const image = template.content.querySelector('svg');
      if (!image || image.querySelector('.error-icon, .error-text')) throw Error('没有有效的 SVG');
      image.querySelectorAll('style, title, desc, defs').forEach(node => node.remove());
      // 一行一个 tspan；直接 textContent 会把上下两行的标识符拼成一个。
      image.querySelectorAll('tspan[x], br').forEach(node => node.before(' '));
      const labels = Array.from(image.querySelectorAll('text, foreignObject'),
        node => node.textContent.trim()).filter(Boolean);
      if (!labels.length) throw Error('SVG 没有可见标签');
      r.labels[i] = labels;
      r.ok++;
    } catch (e) {
      r.bad.push({i, msg: String((e && (e.message || e.str)) || e)});
    }
    r.settled++;
  }
  r.done = true;
})(%s)""" % json.dumps(sources)
    chrome.eval(boot)

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(3)
        if chrome.eval("window.__r && window.__r.done"):
            break
    result = json.loads(chrome.eval("JSON.stringify(window.__r)"))
    # 没跑完就是没跑完：ok + bad 少于总数，说明剩下的图卡住了。
    # 这时候不能把已测的那部分当成结论——「测了一半」和「全测了」必须能分开。
    if (not result.get('done') or result.get('settled') != len(sources)
            or result.get('ok') != len(result.get('labels', {}))
            or len(result['bad']) + len(result['labels']) != len(sources)):
        raise SystemExit(
            "渲染没跑完：%d 张里只跑完 %d 张（超时 %d 秒）。"
            "这次的数字不作数——先查 mermaid 是不是真的加载上了。"
            % (len(sources), result.get("settled", 0), timeout_s))
    for idx, labels in result['labels'].items():
        missing = missing_identifiers(sources[int(idx)], labels)
        if missing:
            result['bad'].append({'i': int(idx), 'msg': 'SVG 丢失标识符：' + ', '.join(missing)})
            result['ok'] -= 1
    return result


def build_report(sources: OrderedDict, result: dict) -> dict:
    keys = list(sources)
    records = []
    fingerprints = {}
    for idx, src in enumerate(keys):
        labels = result['labels'].get(str(idx), [])
        normalized = sorted(re.sub(r'\s+', '', label) for label in labels)
        fingerprints[fingerprint(src)] = {
            'pages': sorted(sources[src]),
            'labels': fingerprint('\n'.join(normalized)) if labels else None,
        }
    for item in result['bad']:
        src = keys[item['i']]
        records.append({'message': item['msg'], 'source': src, 'pages': sources[src]})
    return {'total': len(keys), 'ok': result['ok'], 'bad': records, 'fingerprints': fingerprints}


def main() -> int:
    ap = argparse.ArgumentParser(description="找出渲染不出来或标识符丢失的 mermaid 图")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--public", default=PUBLIC, help="产物目录（默认 public/）")
    mode.add_argument("--docs", action="store_true", help="按知识树直接检查 Markdown 源图，用本机 npm 依赖")
    ap.add_argument("--list", action="store_true", help="逐条列出坏图（含所在页面）")
    ap.add_argument("--filter", metavar="PREFIX", default="",
                    help="只列出页面路径以 PREFIX 开头的坏图")
    ap.add_argument("--json", metavar="FILE", help="把结果和指纹写成 JSON")
    ap.add_argument("--baseline", type=Path, help="与之前全绿报告中的源码和可见标签指纹比对")
    ap.add_argument("--timeout", type=int, default=2400, help="渲染超时秒数（默认 2400）")
    args = ap.parse_args()
    if args.baseline and args.json and args.baseline.resolve() == Path(args.json).resolve():
        ap.error('--json 不能覆盖 --baseline')
    repo = Path(REPO)
    sources = collect_docs(repo) if args.docs else collect_sources(args.public)
    if not sources:
        raise SystemExit('没有找到 mermaid 图，请检查知识树或产物目录')
    print("唯一 mermaid 源码数：%d" % len(sources), flush=True)
    with tempfile.TemporaryDirectory(prefix='mermaid-boot-') as tmp:
        if args.docs:
            version = docs_boot(repo, Path(tmp))
            directory, page = tmp, 'index.html'
            print('Mermaid ' + version, flush=True)
        else:
            directory, page = args.public, next(iter(sources.values()))[0]
        url, shutdown = serve(directory)
        try:
            with Chrome() as chrome:
                result = render_all(chrome, list(sources), url + '/' + page.replace(os.sep, '/'), args.timeout)
        finally:
            shutdown()
    report = build_report(sources, result)
    if args.docs:
        report['mermaid'] = version
    records = report['bad']
    print("检查成功：%d　失败：%d" % (report['ok'], len(records)))
    changes = {}
    if args.baseline:
        previous = json.loads(args.baseline.read_text(encoding='utf-8'))
        try:
            changes = compare_baseline(previous, report['fingerprints'])
        except ValueError as exc:
            ap.error(str(exc))
        report['diff'] = changes
        for kind, keys in changes.items():
            print(f'{kind}: {len(keys)}')
            for key in keys:
                rows = previous if kind == 'removed' else report
                print(' ', key, *rows['fingerprints'][key]['pages'])
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
        print("结果已写到 %s" % args.json)

    if args.list:
        shown = 0
        for rec in records:
            pages = rec["pages"]
            if args.filter:
                pages = [p for p in pages if p.startswith(args.filter)]
                if not pages:
                    continue
            shown += 1
            print("--- %s" % rec["message"].split("\n")[0])
            print("    页面：%s" % ", ".join(pages[:3]))
            for line in rec["source"].split("\n")[:4]:
                print("    | %s" % line)
        print("共 %d 张坏图" % shown)

    return 1 if records or any(changes.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
