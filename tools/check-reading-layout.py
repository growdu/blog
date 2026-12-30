#!/usr/bin/env python3
"""Run after build:public. Check actual layout with the same offline Chrome as Mermaid."""
import json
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
        expect(f'document.readyState === "complete" && !!document.querySelector({json.dumps(selector)})')

    fits = 'document.documentElement.scrollWidth <= innerWidth'
    chrome.cmd('Page.addScriptToEvaluateOnNewDocument', {
        'source': """localStorage.setItem('cn-banner-dismissed', '1');
        window.vitals = {cls:0};
        new PerformanceObserver(l => { for(const e of l.getEntries()) vitals.lcp = Math.round(e.startTime); })
          .observe({type:'largest-contentful-paint',buffered:true});
        new PerformanceObserver(l => { for(const e of l.getEntries()) if(!e.hadRecentInput) vitals.cls += e.value; })
          .observe({type:'layout-shift',buffered:true});"""})
    resize(390, 844)
    visit('/', '.lane-card')
    expect('!document.querySelector(`script[src*="lightgallery"],script[src*="3d-carousel"]`)')
    # Report timing rather than failing on shared runner jitter. No field INP in a synthetic visit.
    expect('window.vitals?.lcp > 0')
    print('Mobile home (local):', chrome.eval('window.vitals'), 'budget: LCP 2500ms, CLS 0.1')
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
    chrome.eval('document.querySelector(".home-picks").click()')
    expect('document.querySelectorAll("#reading-picks li").length >= 15')
    expect(fits)
    resize(1440, 900)
    visit('/archives/', '#post-calendar canvas')
    expect('document.querySelectorAll(".archive-years details a").length > 1')
    resize(390, 844)
    expect(fits)
    visit('/learning/postgresql/', '.course-jump')
    expect('document.documentElement.scrollHeight < 6000')
    expect('document.querySelectorAll("[data-route]").length === 3')
    chrome.eval('document.querySelector("[data-route] summary").click()')
    expect('document.querySelector(".route-next").textContent.includes("0 / 4") && !document.querySelector("#study-routes").textContent.includes("NaN")')
    chrome.eval('location.hash = "stage-L01"')
    expect('document.querySelector("#stage-L01").closest("details").open')
    expect(fits)
    chrome.eval('document.querySelector(".course-jump a[href*=series-map]").click()')
    expect('document.querySelector("#series-map").closest("details").open')
    expect(fits)
    chrome.eval('M.Modal.getInstance(document.querySelector("#searchModal")).open(); '
                'document.querySelector("#searchInput").value="MVCC"; '
                'document.querySelector("#searchInput").dispatchEvent(new Event("input"))')
    expect('document.querySelector("#searchScope").checked && !!document.querySelector("#search-article")')
    chrome.eval('document.querySelector("#searchScope").click()')
    expect('!document.querySelector("#searchScope").checked && !!document.querySelector("#search-article")')
    visit('/learning/postgresql/L14/', '#series-progress a')
    expect('document.querySelector("#series-progress a").pathname.includes("/L14-basics/")')
    chrome.eval('StudyProgress.save("post",JSON.parse(document.querySelector("#series-progress").dataset.lessons)[0],{read:true,title:"逻辑复制基础"})')
    visit('/learning/postgresql/L14/', '#series-summary[open]')
    expect('!!document.querySelector(`#series-summary a[href$="/L16/"]`)')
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
    expect('!!document.querySelector(".code-reader") && !document.querySelector(".inline-lab iframe")')
    chrome.eval('document.querySelector(".code-reader button[aria-pressed]").click()')
    chrome.eval('document.querySelector(".reader-lines span").click()')
    expect('!!document.querySelector(".reader-lines .marked")')
    chrome.eval('document.querySelector(".reader-tools button:last-child").click()')
    expect('!!document.querySelector("dialog[open] .code-reader")')
    chrome.eval('document.querySelector(".reader-screen").close()')
    chrome.eval('document.querySelector(".inline-lab summary").click()')
    frame = 'document.querySelector(".inline-lab iframe")?.contentDocument'
    expect(f'!!{frame}?.querySelector("#choices button")')
    expect('!StudyProgress.read("lab","logical-replication.update").ts')
    chrome.eval(f'{frame}.querySelector("#choices button").click()')
    expect('StudyProgress.read("lab","logical-replication.update").wrong === 1')
    expect(f'{frame}.querySelector("#answer").textContent.includes("订阅端提交后")')
    expect('document.querySelector(".inline-lab iframe").clientHeight > innerHeight * .65')
    expect(f'{frame}.documentElement.scrollWidth <= {frame}.documentElement.clientWidth')
    chrome.eval('document.querySelector(".inline-lab summary").click()')
    expect('!document.querySelector(".inline-lab iframe")')
    visit('/labs/', '#lab-groups button')
    visible = 'document.querySelectorAll(".lab-catalog > section:not([hidden])").length'
    expect(visible + ' === 12')
    chrome.eval('document.querySelector("#lab-more").click()')
    expect(visible + ' === 24')
    chrome.eval('document.querySelector("[data-group=featured]").click()')
    expect(visible + ' === document.querySelectorAll("[data-featured=true]").length')
    expect(fits)
    visit('/labs/logical-replication/#update', '#options button:nth-child(2)')
    chrome.eval('document.querySelector("#options button:nth-child(2)").click(); '
                'document.querySelector("#next").click()')
    visit('/labs/', '#lab-recent a')
    visit('/labs/logical-replication/#update', '#lab-continue')
    expect('StudyProgress.read("lab","logical-replication.update").step === 2')
    chrome.eval('document.querySelector("#lab-continue").click()')
    expect('document.querySelector("#count").textContent.startsWith("2 / 3")')
    visit('/study/', '#study-next a[href*="resume=1"]')
    expect('!document.querySelector("#study-export").disabled')
    expect('["complete","week","pending","collections"].every(k => document.querySelector("#study-"+k+" a"))')
    chrome.eval('window.backup = StudyProgress.transfer({}, [{id:"logical-replication.update",branches:2}],"/"); '
                'window.snapshot = backup.dump(); StudyProgress.clear(); backup.restore(snapshot)')
    expect('StudyProgress.read("lab","logical-replication.update").branch === 1')
    expect(fits)
    chrome.eval('document.body.classList.add("DarkMode")')
    expect('getComputedStyle(document.querySelector("#study-home summary")).color === "rgb(224, 235, 242)"')
    chrome.eval('document.querySelector(`#study-next a[href*="resume=1"]`).click()')
    expect('document.querySelector("#count")?.textContent.startsWith("2 /")')
    expect('document.querySelector("#options button:nth-child(2)").getAttribute("aria-pressed") === "true"')
    visit('/labs/', '#lab-recent a')
    chrome.eval('M.Modal.getInstance(document.querySelector("#searchModal")).open(); '
                'document.querySelector("#searchInput").value="逻辑复制"; '
                'document.querySelector("#searchInput").dispatchEvent(new Event("input"))')
    expect('!!document.querySelector("#searchResult [data-group=lab]")')
    chrome.eval('document.querySelector("#searchResult [data-group=lab]").click()')
    expect('document.activeElement.id === "search-lab"')
    print(f'Chrome: {len(SIZES)} home layouts, archive, learning, article, lab resume and search OK')


if __name__ == '__main__':
    base, stop = browser['serve']('public')
    try:
        with browser['Chrome']() as tab:
            check(tab, base)
    finally:
        stop()
