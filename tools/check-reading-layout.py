#!/usr/bin/env python3
"""Run after build:public. Check actual layout with the same offline Chrome as Mermaid."""
import runpy
import time
from pathlib import Path

browser = runpy.run_path(str(Path(__file__).with_name('check-mermaid.py')))
SIZES = [(360, 800), (390, 844), (430, 932), (768, 1024), (1024, 768),
         (1280, 600), (1366, 768), (1366, 800), (1440, 900), (1920, 1080)]


def check(chrome, url):
    def resize(width, height):
        chrome.cmd('Emulation.setDeviceMetricsOverride', dict(
            width=width, height=height, mobile=width < 600, deviceScaleFactor=1))
        time.sleep(.15)  # allow ResizeObserver / layout to settle

    def expect(condition):
        for _ in range(60):
            if chrome.eval(condition):
                return
            time.sleep(.1)
        raise AssertionError((chrome.eval('[location.pathname,innerWidth,innerHeight]'), condition))

    def visit(path, selector):
        chrome.cmd('Page.navigate', {'url': url + path})
        expect(f'document.readyState === "complete" && !!document.querySelector("{selector}")')

    fits = 'document.documentElement.scrollWidth <= innerWidth'
    chrome.cmd('Page.addScriptToEvaluateOnNewDocument', {
        'source': "localStorage.setItem('cn-banner-dismissed', '1')"})
    resize(390, 844)
    visit('/', '.lane-card')
    for w, h in SIZES:
        resize(w, h)
        expect(fits)
        expect('document.querySelector(".stat-card").getBoundingClientRect().top >= '
               'document.querySelector("#headNav").getBoundingClientRect().bottom')
        if w < 600:
            expect('document.querySelector(".lane-card").getBoundingClientRect().bottom <= innerHeight')
    resize(390, 844)
    chrome.eval('document.querySelector(".habits__compact").click()')
    expect('document.querySelector(".habits__ladder").offsetHeight > 0')
    chrome.eval('document.querySelector(".habits__compact").click()')
    expect('!document.querySelector(".habits__ladder").offsetHeight')
    chrome.eval('document.querySelector(".lane-card__stage--more").click()')
    expect('document.querySelector(".lane-card__stage:nth-child(4) a").offsetHeight > 0')
    resize(1440, 900)
    visit('/archives/', '#post-calendar canvas')
    resize(390, 844)
    expect(fits)
    visit('/learning/postgresql/', '.course-jump')
    expect('document.documentElement.scrollHeight < 6000')
    chrome.eval('location.hash = "stage-L01"')
    expect('document.querySelector("#stage-L01").closest("details").open')
    expect(fits)
    chrome.eval('location.hash = "series-map"')
    expect('document.querySelector("#series-map").closest("details").open')
    expect(fits)
    visit('/learning/postgresql/L14/', '#series-progress a')
    expect('document.querySelector("#series-progress a").pathname.includes("/L14-basics/")')
    post = max(Path('public').glob('**/13-logical-replication/index.html'), key=lambda p: p.stat().st_size)
    resize(1366, 768)
    visit('/' + post.parent.relative_to('public').as_posix() + '/', '#articleContent pre')
    expect('!!document.querySelector("#toc-aside.expanded")')
    chrome.eval('scrollTo(0,1100)')
    expect('scrollY > 500 && !document.querySelector("#toc-aside.expanded")')
    resize(390, 844)
    expect(fits)
    expect('["post-actions", "backTop"].every(id => getComputedStyle(document.getElementById(id)).position === "static")')
    chrome.eval('scrollTo(0,0)')
    expect('scrollY === 0 && document.querySelector(".reading-title h1").getBoundingClientRect().top >= 56')
    expect('document.querySelector("#articleContent").getBoundingClientRect().top < 560')
    chrome.eval('document.querySelector("#floating-toc-btn button").click()')
    expect('document.querySelector("#toc-aside").offsetWidth > 0')
    chrome.eval('document.querySelector("#toc-content a").click()')
    expect('!document.querySelector("#toc-aside").offsetWidth && scrollY > 0')
    chrome.eval('document.querySelector("#study-read").click()')
    expect('document.querySelector("#study-read").getAttribute("aria-pressed") === "true"')
    print(f'Chrome: {len(SIZES)} home layouts, archive resize and article controls OK')


if __name__ == '__main__':
    base, stop = browser['serve']('public')
    try:
        with browser['Chrome']() as tab:
            check(tab, base)
    finally:
        stop()
