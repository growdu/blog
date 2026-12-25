#!/usr/bin/env python3
"""build-vip.py —— 精华系列静态页直出（/vip/）+ 公开文章隐藏入口注入。

M2 范围：正文 AES-GCM 加密 + 解锁中心（答题）+ 隐藏入口徽标 + localStorage
凭证。M3 会把校验与密钥收进服务端（auth_request），M2 的「答案/密钥进
bundle、凭证可 F12 伪造」是**接受的边界**——此时无付款，绕过无利可图。
设计正本 ``design/精华系列与付费解锁设计.md``。

数据源是**私有仓**在本机的检出 ``./vip``（公开仓把它 gitignore）。目录不
存在就**显式失败**：一次部署悄悄丢掉整个精华区，比构建红严重得多（不静默
成功）。

内容密钥 ``<vip-dir>/content-key``（64 位 hex = 32 字节）也住私有仓——私有
仓本来就是站长的密文保险柜，CI 随检出拿到，公开仓零密钥。缺失时用
``--gen-key`` 生成（本地初始化用；CI 检出的仓里永远有）。

产物（确定性输出：同输入同字节；期号默认当前 UTC 日期，可用 --period 钉死）：

  public/vip/index.html                        落地页（橱窗 + 解锁状态）
  public/vip/unlock/index.html                 解锁中心（入口守卫 + 答题）
  public/vip/read/<目录>/<slug>/index.html     阅读页（密文正文，解锁后解密）
  public/<某篇公开文章>/index.html             隐藏入口徽标（每期恰好一篇）
"""

import argparse
import base64
import hashlib
import html
import json
import os
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import docsource  # noqa: E402  随 sync-hexo 的同款导入方式

try:
    import mistune  # noqa: E402
except ImportError:
    # CI 与新环境最容易撞上：mistune 在 requirements/dev.txt，但 build 作业
    # 不装 dev.txt。报错要说清装法，别让人对着 ModuleNotFoundError 猜。
    print("错误：缺 mistune（markdown 渲染）。装法：python3 -m pip install "
          "mistune，或 pip install -r requirements/dev.txt；CI 侧的安装写在 "
          "hexo.yml 的 Build vip pages 步骤里。")
    sys.exit(2)

try:
    import yaml  # noqa: E402
except ImportError:
    print("错误：缺 pyyaml（front matter 解析）。装法：python3 -m pip install pyyaml。")
    sys.exit(2)

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402
except ImportError:
    print("错误：缺 cryptography（正文加密）。装法：python3 -m pip install "
          "cryptography；CI 侧同在 Build vip pages 步骤里。")
    sys.exit(2)

VIP_TOKEN = "vipToken"  # localStorage：服务端签发的 HMAC 凭证（M3）
VIP_KEY = "vipKey"      # localStorage：凭证校验后下发的内容密钥（hex）
VIP_WM = "vipWatermark"  # localStorage：零宽水印（M4，兑换码编码，溯源用）

# 极简阅读版式：不依赖主题，自带全部样式。配色取站内正文的观感
# （米白底、深灰正文、等宽代码块），别加任何动画/装饰。
_CSS = """\
*{box-sizing:border-box}
body{margin:0;background:#f4f7f8;color:#263238;font-family:-apple-system,'PingFang SC',\
'Hiragino Sans GB','Microsoft YaHei',sans-serif;line-height:1.75}
.wrap{max-width:1000px;margin:36px auto;padding:32px 36px 56px;background:#fff;\
border:1px solid #e6ebee;border-radius:16px;box-shadow:0 8px 30px rgba(31,41,51,.045)}
a{color:#087e8b;text-decoration:none}a:hover{color:#075d67;text-decoration:underline}
.crumb{font-size:13px;color:#87929a;margin-bottom:18px}
h1{font-size:1.9rem;margin:12px 0 8px;line-height:1.4;letter-spacing:-.02em}
h2{font-size:1.3rem;margin:0 0 12px}
.desc{color:#687780;font-size:.95rem;margin:0 0 18px}
.vip-hero{position:relative;overflow:hidden;padding:34px 38px 26px;border-radius:14px;\
background:radial-gradient(ellipse at 88% 5%,rgba(190,151,70,.22),transparent 34%),\
linear-gradient(120deg,#17252a,#24363a 62%,#304347);border:1px solid #31484b;color:#fff}
.vip-hero:after{content:"✦";position:absolute;right:46px;top:20px;color:rgba(220,190,124,.22);font-size:112px;line-height:1}
.vip-hero__eyebrow,.vvip-label{position:relative;z-index:1;color:#d6bb78;font-size:.74rem;font-weight:700;letter-spacing:.14em}
.vip-hero__eyebrow b{display:inline-block;padding:3px 8px;border:1px solid #b89b59;border-radius:4px;color:#e2ca8d}
.vip-hero h1{position:relative;z-index:1;margin:10px 0 7px;font-size:2.2rem;color:#fff}
.vip-hero .desc{position:relative;z-index:1;max-width:680px;margin:0;color:#d2dcdd;font-size:1rem}
.vip-hero__rule{position:relative;z-index:1;width:44px;height:2px;margin:21px 0 10px;background:#c7a75d}
.vip-hero__meta{position:relative;z-index:1;color:#d7c795;font-size:.78rem;letter-spacing:.08em}
.vip-hero__meta i{display:inline-block;width:3px;height:3px;margin:0 10px 3px;border-radius:50%;background:#bca15f}
.vip-content{padding-top:8px}
.vip-section-head{display:flex;align-items:end;justify-content:space-between;margin:27px 2px 14px}
.vip-kicker{color:#9b8249;font-size:.68rem;font-weight:700;letter-spacing:.16em}
.vip-section-head h2{margin:3px 0 0;font-size:1.28rem;color:#263238}
.vip-count{color:#87929a;font-size:.82rem}
.vip-unlock-action{display:inline-block;margin:0 2px 4px;padding:9px 14px;border:1px solid #d9cfaa;\
border-radius:8px;color:#806521;font-size:.84rem;font-weight:600;background:#fffdf8}
.vip-unlock-action:hover{background:#f8f2df;text-decoration:none}.vip-unlock-action b{margin-left:4px}
.notice{border:1px solid #d7e8ea;background:#f1f8f9;color:#36575d;border-radius:10px;\
padding:14px 18px;font-size:.9rem;margin:0 0 20px}
.group{margin-top:26px;padding:20px 22px;border:1px solid #e5eaed;border-radius:12px;\
background:#fff}.group h2{font-size:1.15rem;border-bottom:1px solid #e8edef;\
padding-bottom:10px}
.group>h2{border:0;padding:0;margin-bottom:14px}
.vip-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
.item{position:relative;display:flex;flex-direction:column;min-height:205px;margin:0;padding:19px 21px;\
border:1px solid #e7e2d5;border-radius:10px;background:linear-gradient(145deg,#fffefa,#fff);\
box-shadow:0 3px 12px rgba(65,55,32,.035);transition:border-color .18s,transform .18s,box-shadow .18s}
.item:hover{border-color:#c8b579;transform:translateY(-2px);box-shadow:0 8px 20px rgba(65,55,32,.08)}
.vip-card__top{display:flex;justify-content:space-between;margin-bottom:13px;color:#9b8249;font-size:.66rem;font-weight:700;letter-spacing:.14em}
.vip-card__top span:last-child{font-variant-numeric:tabular-nums;color:#b1a98f}
.item a:not(.vip-card__read){font-size:1.04rem;font-weight:650;line-height:1.5;color:#263238}
.item a:hover{color:#806521;text-decoration:none}
.item .d{color:#687780;font-size:.88rem;margin-top:9px;display:-webkit-box;\
-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
.vip-card__read{margin-top:auto;padding-top:16px;color:#806521;font-size:.83rem;font-weight:600}
.vip-card__read b{padding-left:3px;font-size:1rem}
#vvip-card{margin-top:22px;border-color:#e8e0c8;background:linear-gradient(125deg,#fffdf7,#fff)}
#vvip-card h2{margin:5px 0 8px;color:#3f3a2d;border:0;padding:0}
#vvip-card .item{min-height:0;padding:0;border:0;background:transparent}
#vvip-card .vvip-link{display:inline-block;margin-top:14px;color:#806521;font-size:.92rem}
pre{background:#2d333b;color:#cdd9e5;padding:12px 14px;border-radius:8px;\
overflow:auto;font-size:.86rem;line-height:1.5}
code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
p>code,li>code{background:#ece7d8;padding:1px 5px;border-radius:3px;font-size:.9em}
table{border-collapse:collapse;margin:14px 0;font-size:.92rem;max-width:100%}
th,td{border:1px solid #dce3e6;padding:8px 12px}th{background:#f3f7f8}
blockquote{margin:14px 0;padding:4px 16px;border-left:3px solid #7bb8bf;color:#5c6b70}
.quiz-progress{display:inline-flex;align-items:center;gap:5px;margin:12px 0 4px;padding:5px 12px;border:1px solid #d9cfaa;border-radius:99px;background:#fffdf8;color:#806521;font-size:.82rem;font-weight:650}
.quiz-q{margin:16px 0 12px;padding:22px 24px;border:1px solid #e2e8eb;border-radius:14px;background:#fbfcfd;box-shadow:0 6px 22px rgba(31,54,60,.05)}
.quiz-q p{margin:4px 0 14px;font-size:1.04rem;line-height:1.65}
.quiz-q label{display:flex;align-items:center;gap:9px;margin:8px 0;padding:11px 13px;border:1px solid #e2e8eb;border-radius:9px;cursor:pointer;transition:border-color .15s,background .15s}
.quiz-q label:hover{background:#eef6f7;border-color:#b9d8dc}
.quiz-q label.checked{border-color:#087e8b;background:#eaf7f8}
.quiz-q input{accent-color:#087e8b;margin:0}
.quiz-nav-tip{margin:2px 0 0;color:#687780;font-size:.85rem}
.quiz-q p{margin:4px 0 10px}.quiz-q label{display:block;margin:8px 0;padding:8px 10px;\
border-radius:7px;cursor:pointer}.quiz-q label:hover{background:#eef6f7}
.quiz-q input{accent-color:#087e8b}
.quiz-opts button{margin:12px 6px 0 0;padding:10px 18px;border:1px solid #087e8b;\
background:#087e8b;color:#fff;border-radius:8px;cursor:pointer;font-size:.95rem}
.quiz-opts button:hover{background:#075d67}.quiz-opts button.alt{background:transparent;color:#087e8b}
.screen{padding:22px 24px;border:1px solid #e5eaed;border-radius:12px;background:#fff}
.screen h1{margin-top:0}
.screen input:not([type=radio]){max-width:100%;min-height:42px;padding:9px 12px!important;\
border:1px solid #d5dfe3!important;border-radius:8px!important;font:inherit}
.screen input:focus{outline:2px solid rgba(8,126,139,.18);border-color:#087e8b!important}
.screen button{min-height:40px;border-radius:8px!important;cursor:pointer}
.screen figure img{max-width:100%;height:auto}
.screen{display:none}.screen.on{display:block}
.status-chip{display:inline-block;margin-left:10px;padding:2px 10px;border-radius:99px;\
font-size:.78rem;background:#edf4f5;color:#527178;vertical-align:middle}
@media(max-width:640px){.wrap{margin:0;padding:18px 14px 36px;border:0;border-radius:0;box-shadow:none}\
.group{padding:16px}.vip-hero{padding:24px 20px}.vip-hero h1{font-size:1.7rem}.vip-hero:after{right:15px;font-size:82px}\
.vip-section-head{align-items:start;gap:8px;flex-direction:column}.vip-count{font-size:.78rem}\
.vip-grid{grid-template-columns:1fr}.item{min-height:0;padding:17px}.screen{padding:18px 14px}h1{font-size:1.55rem}\
.screen p{overflow-wrap:anywhere}}
"""

# 隐藏剧情入口：本周仅注入一篇文章；文章阅读到 75% 后出现角色浮层。
# click 记录对应剧情，再播放胸口钥匙飞出动画并进入 VIP 橱窗。
_STORY_LOADER_TEMPLATE = """<div id="vip-story-root" data-from="{frm}" aria-live="polite"></div>
<script src="/vip/story.js" defer></script>"""

_STORY_BOOTSTRAP_TEMPLATE = """(function(){var root=document.getElementById('vip-story-root');if(!root)return;
var here=location.pathname.replace(/index\\.html$/,'');
function read(k){try{return localStorage.getItem(k);}catch(e){return null;}}
function write(k,v){try{localStorage.setItem(k,v);}catch(e){}}
function pick(list,avoid){if(!list||!list.length)return null;
var pool=list.filter(function(x){return x!==here&&x!==avoid});
if(!pool.length)pool=list.filter(function(x){return x!==here});
if(!pool.length)pool=list;
return pool[Math.floor(Math.random()*pool.length)];}
function rotate(tier,other){var m2=window.__storyManifest;if(!m2)return;
var conf=m2[tier],otherCur=read(other+'StoryCurrent');
var next=pick(conf.pool,otherCur);if(next)write(tier+'StoryCurrent',next);}
fetch('/vip/story-manifest.json').then(function(r){if(!r.ok)throw 0;return r.json();})
.then(function(m){window.__storyManifest=m;
var tiers=['vvip','vip'];
for(var i=0;i<tiers.length;i++){var tier=tiers[i],conf=m[tier];if(!conf)continue;
var current=read(tier+'StoryCurrent')||conf.target;
if(current!==here)continue;
var seenKey='vipStorySeen:'+tier+':'+here;
if(read(seenKey)==='1'||read(tier+'StoryUnlocked')==='1')continue;
fetch(tier==='vvip'?'/vip/story-vvip.html':'/vip/story.html')
.then(function(r){if(!r.ok)throw 0;return r.text();}).then(function(html){
html=html.replace('{frm}',tier+':'+here);
var range=document.createRange();var frag=range.createContextualFragment(html);
document.body.appendChild(frag);var gate=document.getElementById('vip-gate');
if(gate)requestAnimationFrame(function(){gate.classList.add('on');});
try{write('vipStorySeen:'+tier+':'+here,'1');rotate(tier,tiers.find(function(x){return x!==tier;}));}catch(e){}});
break;}}).catch(function(){});})();"""

# 隐藏剧情入口：本周仅注入一篇文章；文章阅读到 75% 后出现角色浮层。

_BADGE_TEMPLATE = """<div id="vip-gate" data-from="{frm}" aria-live="polite"><style>
#vip-gate{position:fixed;z-index:2147483000;right:22px;bottom:22px;pointer-events:none;font-family:inherit}
#vip-gate.on{display:block}#vip-gate .story-card{position:relative;display:grid;grid-template-columns:168px 1fr;
pointer-events:auto;
align-items:center;gap:18px;width:min(480px,calc(100vw - 44px));padding:20px 24px 20px;overflow:hidden;
border:1px solid rgba(226,204,149,.68);border-radius:20px;background:linear-gradient(135deg,#fffdf8,#f5f0e4);
box-shadow:0 18px 48px rgba(24,38,45,.18);animation:vipStoryIn .58s cubic-bezier(.2,.8,.2,1) both}
#vip-gate[data-tier="vvip"] .story-card{background:linear-gradient(135deg,#fff,#edf1fb);border-color:#d7c98e}
#vip-gate .story-art{width:100%;height:190px;object-fit:contain;align-self:end;transform:translateY(10px) scale(.92);
filter:drop-shadow(0 10px 16px rgba(53,54,42,.16));animation:vipSwordsmanIn .8s .12s cubic-bezier(.2,.8,.2,1) both}
#vip-gate .story-copy{position:relative;z-index:1;color:#29363a}
#vip-gate .story-kicker{font-size:11px;letter-spacing:.16em;font-weight:800;color:#a48745}
#vip-gate[data-tier="vvip"] .story-kicker{color:#8273ac}
#vip-gate .story-copy h2{margin:7px 0 9px;font-size:20px;line-height:1.35;color:#263238}
#vip-gate .story-copy p{margin:0;color:#657278;font-size:14px;line-height:1.75}
#vip-gate .story-enter{position:relative;margin-top:16px;padding:10px 15px;border:0;border-radius:9px;
background:#25383b;color:#f7e9bd;font-family:inherit;font-size:14px;font-weight:600;cursor:pointer;box-shadow:0 5px 14px rgba(37,56,59,.18)}
#vip-gate[data-tier="vvip"] .story-enter{background:#39334f;color:#f4e8be}
#vip-gate .vvip-invite{margin-top:14px!important;font-size:12px!important}
#vip-gate .vvip-invite button{padding:0;border:0;background:none;color:#88713d;font:inherit;text-decoration:underline;cursor:pointer}
#vip-gate .story-close{position:absolute;z-index:3;top:10px;right:11px;width:31px;height:31px;border:0;
border-radius:50%;background:rgba(33,45,49,.08);color:#526066;font-size:22px;cursor:pointer}
#vip-gate .story-key{position:absolute;z-index:5;left:82px;top:104px;width:38px;height:38px;opacity:0;pointer-events:none;
transform:translate(-50%,-50%) scale(.25) rotate(-30deg);color:#edcf78}
#vip-gate.launching .story-key{animation:vipKeyFly .85s cubic-bezier(.2,.65,.25,1) forwards}
@keyframes vipStoryIn{from{opacity:0;transform:translateY(24px) scale(.96)}to{opacity:1;transform:none}}
@keyframes vipSwordsmanIn{from{opacity:0;transform:translate(-45px,35px) scale(.72)}to{opacity:1;transform:translateY(14px) scale(.92)}}
@keyframes vipKeyFly{0%{opacity:0;transform:translate(-50%,30px) scale(.2) rotate(-30deg)}25%{opacity:1}
100%{opacity:1;transform:translate(190px,-260px) scale(1.6) rotate(35deg)}}
@media(max-width:560px){#vip-gate{right:12px;left:12px;bottom:14px}
#vip-gate .story-card{grid-template-columns:1fr;gap:0;padding:18px 18px 18px;text-align:center;width:100%}
#vip-gate .story-art{height:150px;width:150px;justify-self:center;margin-top:-6px}
#vip-gate .story-copy h2{font-size:19px}#vip-gate .story-key{left:50%;top:44%}}
@media(prefers-reduced-motion:reduce){#vip-gate *,#vip-gate *:before{animation-duration:.01ms!important;transition:none!important}}
</style><section class="story-card" role="dialog" aria-modal="true" aria-labelledby="vip-story-title">
<button class="story-close" type="button" aria-label="稍后再说">×</button>
<img class="story-art" alt="御剑而来的剑仙" src="/images/vip/sword-immortal-vip.png">
<div class="story-copy"><div class="story-kicker">HIDDEN STORY · VIP</div>
<h2 id="vip-story-title">恭喜解开隐藏剧情</h2><p>剑仙携钥而来，精华系列的入口已经为你开启。</p>
<button class="story-enter" type="button" data-tier="vip">接过钥匙，进入 VIP</button>
</div>
<svg class="story-key" viewBox="0 0 48 48" aria-hidden="true"><path fill="currentColor" d="M17 4a13 13 0 1 0 10.9 20.1L31 27v5h5v5h5v7h7V29L37 18.1A13 13 0 0 0 17 4Zm0 8a5 5 0 1 1 0 10 5 5 0 0 1 0-10Z"/></svg>
</section><script>(function(){var root=document.getElementById('vip-gate');if(!root)return;
var article=document.getElementById('articleContent'),shown=false;
try{if(localStorage.getItem('vipStoryUnlocked')==='1')root.querySelector('[data-tier="vip"]').style.display='none';
if(localStorage.getItem('vvipStoryUnlocked')==='1')root.querySelector('[data-tier="vvip"]').style.display='none';}catch(e){}
function threshold(){if(shown||!article)return;
var r=article.getBoundingClientRect();
var passed=window.scrollY+window.innerHeight-(window.scrollY+r.top);
if(passed>=article.scrollHeight*.75){shown=true;
root.classList.add('on');}}
window.addEventListener('scroll',threshold,{passive:true});window.addEventListener('resize',threshold);setTimeout(threshold,500);
root.querySelector('.story-close').addEventListener('click',function(){shown=true;root.classList.remove('on');});
root.querySelectorAll('[data-tier]').forEach(function(button){button.addEventListener('click',function(){
var tier=button.getAttribute('data-tier');root.setAttribute('data-tier',tier);
if(tier==='vvip'){root.querySelector('.story-art').src='/images/vip/sword-immortal-vvip.png';
root.querySelector('.story-kicker').textContent='HIDDEN STORY · VVIP';
root.querySelector('#vip-story-title').textContent='更深一层的隐藏剧情';}
try{localStorage.setItem(tier==='vvip'?'vvipStoryUnlocked':'vipStoryUnlocked','1');}catch(e){}
root.classList.add('launching');setTimeout(function(){location.href='/vip/';},760);
});});})();</script></div>
"""


def _badge_variant(tier):
    """生成对应层级的剧情卡。VVIP 直接以 VVIP 形态出现，不再依赖 VIP 卡跳转。"""
    if tier != "vvip":
        return _BADGE_TEMPLATE
    return (_BADGE_TEMPLATE
        .replace('<div id="vip-gate" data-from="{frm}" aria-live="polite">',
                 '<div id="vip-gate" data-tier="vvip" data-from="{frm}" aria-live="polite">', 1)
        .replace('/images/vip/sword-immortal-vip.png',
                 '/images/vip/sword-immortal-vvip.png', 1)
        .replace('HIDDEN STORY · VIP', 'HIDDEN STORY · VVIP', 1)
        .replace('恭喜解开隐藏剧情', '更深一层的隐藏剧情', 1)
        .replace('剑仙携钥而来，精华系列的入口已经为你开启。',
                 '更华丽的剑仙携钥而来，真实工程项目已经为你开启。', 1)
        .replace('data-tier="vip">接过钥匙，进入 VIP',
                 'data-tier="vvip">接过钥匙，进入 VVIP', 1))


# ---------------------------------------------------------------------------
# 加密
# ---------------------------------------------------------------------------

def load_key(vip_dir, gen=False):
    """读内容密钥（32 字节）。缺失时 --gen-key 生成并写回（本地初始化用）。"""
    path = Path(vip_dir) / "content-key"
    if path.is_file():
        text = path.read_text(encoding="utf-8").strip()
        try:
            key = bytes.fromhex(text)
        except ValueError:
            raise SystemExit("错误：{} 不是合法 hex——内容密钥应是 64 位 hex 字符串"
                             "（32 字节）。".format(path))
        if len(key) != 32:
            raise SystemExit("错误：{} 的密钥长度不是 32 字节（当前 {}）——"
                             "别手改这个文件，删掉后用 --gen-key 重新生成。"
                             .format(path, len(key)))
        return key, path
    if not gen:
        raise SystemExit("错误：{} 不存在——内容密钥住私有仓（CI 随检出拿到）。"
                         "本地初始化跑一次：python3 tools/build-vip.py --gen-key，"
                         "然后把生成的文件提交进私有仓。".format(path))
    key = secrets.token_bytes(32)
    path.write_text(key.hex() + "\n", encoding="utf-8")
    print("已生成内容密钥 → {}（请提交进私有仓；它只住私有仓，别进公开仓）"
          .format(path))
    return key, path


def encrypt_body(plain_text, key):
    """AES-GCM 加密正文。返回 (ciphertext_b64, iv_b64)——b64 便于嵌 HTML。

    IV 不用随机值：构建必须**确定性**（同输入同字节，守卫钉着）。从
    (key, 明文) 派生 IV——同一明文得同一密文（确定性），不同明文必得不
    同 IV（GCM 的 IV 唯一性要求；IV 重用只在「同 key 同 IV 不同明文」时
    灾难，这里的派生方式恰好杜绝了它）。
    """
    data = plain_text.encode("utf-8")
    iv = hashlib.sha256(key + data).digest()[:12]
    ct = AESGCM(key).encrypt(iv, data, None)
    return base64.b64encode(ct).decode(), base64.b64encode(iv).decode()


def decrypt_body(ciphertext_b64, iv_b64, key):
    """加密的逆（测试与排查用；浏览器端等价 JS 在锁定页里）。"""
    ct = base64.b64decode(ciphertext_b64)
    iv = base64.b64decode(iv_b64)
    return AESGCM(key).decrypt(iv, ct, None).decode("utf-8")


# ---------------------------------------------------------------------------
# 隐藏入口：确定性周轮换
# ---------------------------------------------------------------------------

def article_pool(site_dir):
    """公开文章池：``<site>/<年>/<月>/<日>/source-tracks/**/index.html``。

    只认「正文里有 articleContent + tag_share」的页面——沉淀页、合集页、
    vip 页天然被过滤掉。返回相对 site_dir 的路径表（排序确定）。
    """
    site = Path(site_dir)
    pool = []
    if not site.is_dir():
        return pool
    pattern = "[12][0-9][0-9][0-9]/*/*/source-tracks"
    for base in sorted(site.glob(pattern)):
        for page in sorted(base.rglob("index.html")):
            try:
                text = page.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if 'id="articleContent"' in text and 'class="tag_share"' in text:
                pool.append(str(page.relative_to(site)))
    return pool


def pick_article_for_period(pool, period):
    """确定性选取：seed = sha256(期号 + 池清单) → 槽位。

    同期同池必同篇（守卫钉）；换期自动换藏点。
    """
    if not pool:
        raise SystemExit("错误：公开文章池为空——找不到可注入的 article 页面"
                         "（site 目录结构变了？）。不静默跳过注入。")
    digest = hashlib.sha256(
        (period + "\n" + "\n".join(pool)).encode("utf-8")).digest()
    return pool[int.from_bytes(digest[:8], "big") % len(pool)]


def current_period():
    """期号 = 当前 UTC 日期，如 ``2026-12-24``。UTC 保证本机与 CI 一致。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def inject_badge(page_text, from_path):
    """在正文结尾（tag_share 之前）插入徽标。锚点必须恰好一次——异常即报错。"""
    anchor = '<div class="tag_share"'
    if page_text.count(anchor) != 1:
        raise SystemExit("错误：{} 的 tag_share 锚点出现 {} 次（应为 1）——"
                         "页面结构变了，注入不敢下手。".format(from_path,
                                                          page_text.count(anchor)))
    # 模板里满是 CSS 花括号，str.format 会当场炸——占位符用 replace 换。
    badge = _BADGE_TEMPLATE.replace("{frm}", _e(from_path))
    return page_text.replace(anchor, badge + anchor, 1)


# ---------------------------------------------------------------------------
# 母稿解析与页面渲染
# ---------------------------------------------------------------------------

def _e(text):
    """HTML 转义（标题/摘要来自自己的仓库，转义只为防手滑字符）。"""
    return html.escape(str(text), quote=False)


def parse_article(path):
    """读一篇母稿：front matter（yaml）+ 正文（mistune 渲染）。

    标题取法与全站同源（fm title > 正文 H1 > 目录名，docsource 的解析
    处理过转义引号，别在别的工具里再造一份）。
    """
    text = path.read_text(encoding="utf-8")
    fm_text, body = docsource.split_fm(text)
    fm = {}
    if fm_text:
        try:
            fm = yaml.safe_load(fm_text) or {}
        except yaml.YAMLError as exc:
            raise SystemExit("错误：{} 的 front matter 解析失败：{}".format(path, exc))
    title = fm.get("title") or docsource.extract_title(body) \
        or docsource.fallback_title(path)
    description = str(fm.get("description") or "").strip()
    tldr = str(fm.get("tldr") or "").strip()
    body_html = mistune.html(body)
    return {"fm": fm, "title": title, "description": description,
            "tldr": tldr, "body": body, "body_html": body_html}


def collect(vip_dir):
    """收集全部精华文章：``<顶层目录>/<slug>/index.md``，排序确定。"""
    articles = []
    for entry in sorted(p for p in vip_dir.iterdir() if p.is_dir()
                        and not p.name.startswith(".")):
        for slug_dir in sorted(p for p in entry.iterdir() if p.is_dir()
                               and not p.name.startswith(".")):
            index = slug_dir / "index.md"
            if not index.is_file():
                continue
            art = parse_article(index)
            art["group"] = entry.name
            art["slug"] = slug_dir.name
            art["url"] = "read/{}/{}/".format(entry.name, slug_dir.name)
            articles.append(art)
    return articles


def _page(title, description, body, *, noindex, crumb, script=""):
    head = "<meta charset=\"utf-8\">" \
           "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
    if noindex:
        head += "<meta name=\"robots\" content=\"noindex\">"
    crumb_html = "<div class=\"crumb\">{}</div>".format(crumb) if crumb else ""
    script_html = "<script>{}</script>".format(script) if script else ""
    return ("<!DOCTYPE html><html lang=\"zh-CN\"><head>{head}"
            "<title>{t}</title>{d}<style>{css}</style></head><body>"
            "<div class=\"wrap\">{crumb}{body}</div>{script}</body></html>").format(
        head=head, t=_e(title),
        d=("<meta name=\"description\" content=\"{}\">".format(_e(description))
           if description else ""),
        css=_CSS, crumb=crumb_html, body=body, script=script_html)


def render_landing(articles, index_doc, vvip=None):
    """落地页：橱窗 + 解锁状态（读 localStorage，M2 明文标记）。"""
    groups = {}
    for art in articles:
        groups.setdefault(art["group"], []).append(art)
    title = index_doc["title"] if index_doc else "精华系列"
    parts = ["<header class=\"vip-hero\"><div class=\"vip-hero__eyebrow\"><b>VIP</b> · 深度专题</div>"
             "<h1>{}<span class=\"status-chip\" id=\"unlock-chip\">未解锁</span></h1>"
             .format(_e(title))]
    if index_doc and index_doc["description"]:
        parts.append("<p class=\"desc\">{}</p>".format(_e(index_doc["description"])))
    parts.append("<div class=\"vip-hero__rule\"></div><div class=\"vip-hero__meta\">"
                 "源码拆解 <i></i> 工程复盘 <i></i> 实战方法</div></header>"
                 "<div id=\"vip-story-locked\" class=\"notice\" style=\"display:none\">"
                 "你还未开启隐藏剧情，请阅读文章找到钥匙打开后再尝试。</div>"
                 "<main id=\"vip-story-content\" class=\"vip-content\" style=\"display:none\"><div class=\"vip-section-head\">"
                 "<div><span class=\"vip-kicker\">THE COLLECTION</span>"
                 "<h2>逻辑复制 · 精华专题</h2></div>"
                 "<span class=\"vip-count\">{:02d} 篇深度内容</span></div>".format(len(articles)))
    parts.append("<a class=\"vip-unlock-action\" href=\"/vip/unlock/?from=/vip/\">"
                 "继续解锁阅读权限 <b>→</b></a>")
    for group in sorted(groups):
        parts.append("<section class=\"group\"><div class=\"vip-grid\">")
        for idx, art in enumerate(groups[group], 1):
            parts.append(
                "<article class=\"item\"><div class=\"vip-card__top\"><span>VIP NOTE</span>"
                "<span>{n:02d}</span></div><a href=\"{url}\">{t}</a>"
                "<div class=\"d\">{d}</div><a class=\"vip-card__read\" href=\"{url}\">"
                "阅读专题 <b>→</b></a></article>".format(
                    n=idx, url=art["url"], t=_e(art["title"]),
                    d=_e(art["description"] or art["tldr"])))
        parts.append("</div></section>")
    if vvip and vvip.get("enabled"):
        # vvip：工程项目开发——解锁物是私人 GitHub 仓库 + Organization 邀请。
        # 与 vip 同一套机制（答题资格 → 收款码 → 申报 → 批准），在落地页露出。
        desc = _e(vvip.get("desc") or
                  "真实的工程项目开发：解锁私人 GitHub 仓库，接受 Organization 邀请，"
                  "跟着真实工程迭代学习。")
        org = _e(vvip.get("org") or "")
        parts.append(
            "<section class=\"group\" id=\"vvip-card\" style=\"display:none\"><div class=\"vvip-label\">VVIP</div>"
            "<h2>{name}</h2><div class=\"item\"><div class=\"d\">{desc}"
            "</div><a href=\"/vip/unlock/?tier=vvip&amp;from=/vip/\" "
            "class=\"vvip-link\">了解 VVIP 项目 →</a>"
            "{org_tag}</div></section>".format(
                name=_e(vvip.get("name") or "工程项目开发"), desc=desc,
                org_tag=("<div class=\"d\">私有仓库组织：<code>{}</code></div>"
                         .format(org) if org else "")))
        parts.append("<section class=\"group\" id=\"vvip-story-locked\" style=\"display:none\">"
                     "<div class=\"vvip-label\">VVIP</div><h2>真实工程项目</h2>"
                     "<div class=\"d\">阅读途中遇见更华丽的剑仙，开启 VVIP 隐藏剧情后即可查看。</div></section>")
    parts.append("</main>")
    script = ("(function(){var vip=false,vvip=false,token=false;try{"
              "vip=localStorage.getItem('vipStoryUnlocked')==='1';"
              "vvip=localStorage.getItem('vvipStoryUnlocked')==='1';"
              "token=!!(sessionStorage.getItem('vipToken')||localStorage.getItem('vipToken'));"
              "}catch(e){}var open=vip||vvip;"
              "document.getElementById('vip-story-content').style.display=open?'block':'none';"
              "document.getElementById('vip-story-locked').style.display=open?'none':'block';"
              "document.getElementById('unlock-chip').textContent=(open||token)?'已开启':'未开启';"
              "var vc=document.getElementById('vvip-card'),vl=document.getElementById('vvip-story-locked');"
              "if(vc)vc.style.display=vvip?'block':'none';if(vl)vl.style.display=vvip?'none':'block';})();")
    crumb = "<a href=\"/\">← 返回主站</a>"
    return _page(title, index_doc["description"] if index_doc else "",
                 "".join(parts), noindex=False, crumb=crumb, script=script)


def render_locked(art, key, vvip=None):
    """阅读页：密文正文 + 解锁后解密；未解锁只见引导卡（无直达解锁中心
    的链接——拍板 #1，入口只有公开文章里的徽标）。

    M3：内容密钥**不进页面**——页面 JS 凭 localStorage 里的服务端凭证
    向 /_unlock/key 换取密钥再解密。凭证无效/过期时清掉残料、保持引导卡。
    """
    ct_b64, iv_b64 = encrypt_body(art["body_html"], key)
    vvip_note = ""
    if vvip and vvip.get("enabled"):
        vvip_note = ("<p class=\"desc\" style=\"margin-top:28px\">更进一步："
                     "<a href=\"/vip/unlock/?tier=vvip&amp;from=/vip/read/\">"
                     "VVIP · {}</a>——解锁私人 GitHub 仓库与 Organization 邀请，"
                     "跟着真实工程项目走。</p>").format(
            _e(vvip.get("name") or "工程项目开发"))
    body = ("<div class=\"notice\">{notice}</div>"
            "<h1>{t}</h1>"
            "<p class=\"desc\">{d}</p>"
            "<div id=\"vip-locked-card\" class=\"notice\">本文需解锁后阅读：在任意"
            "公开文章里寻找 <b>&#128273; 隐藏入口</b>，进入解锁中心答题、全对即解锁。"
            "同一浏览器解锁一次，全部精华长期可读（凭证 30 天有效，过期重答）。</div>"
            "<div id=\"vip-body\"></div>{vvip_note}").format(
        notice="正文以密文分发；解密密钥由解锁服务在凭证校验通过后下发。",
        t=_e(art["title"]), d=_e(art["description"]), vvip_note=vvip_note)
    script = """
(async function(){
  var CIPHER='%(ct)s', IVB64='%(iv)s';
  function b64(u){return Uint8Array.from(atob(u),function(c){return c.charCodeAt(0)});}
  function hexBytes(h){var u=new Uint8Array(h.length/2);
    for(var i=0;i<u.length;i++)u[i]=parseInt(h.substr(i*2,2),16);return u;}
  try{
    var token=null;
    try{token=sessionStorage.getItem('%(token)s')||localStorage.getItem('%(token)s');}
    catch(e){}
    if(!token||!document.getElementById('vip-body'))return;
    var r=await fetch('/_unlock/key',{headers:{'Authorization':'Bearer '+token}});
    if(!r.ok){
      if(r.status===401){
        try{sessionStorage.removeItem('%(token)s');
            localStorage.removeItem('%(token)s');}catch(e){}
      }
      return;}
    var data=await r.json();
    var ck=await crypto.subtle.importKey('raw',hexBytes(data.key),'AES-GCM',
                                         false,['decrypt']);
    var plain=await crypto.subtle.decrypt({name:'AES-GCM',iv:b64(IVB64)},ck,b64(CIPHER));
    var wm=null;
    try{wm=sessionStorage.getItem('%(wm)s')||localStorage.getItem('%(wm)s');}catch(e){}
    var html=new TextDecoder().decode(plain);
    if(wm)html=wm+html;  /* 零宽水印垫在正文头：不可见，随复制外传可溯源 */
    document.getElementById('vip-body').innerHTML=html;
    var card=document.getElementById('vip-locked-card');
    if(card)card.style.display='none';
  }catch(e){console.error('vip unlock render failed',e);}
})();
""" % {"ct": ct_b64, "iv": iv_b64, "token": VIP_TOKEN, "wm": VIP_WM}
    crumb = "<a href=\"/vip/\">← 返回精华系列</a> · <a href=\"/\">返回主站</a>"
    return _page(art["title"], art["description"], body,
                 noindex=True, crumb=crumb, script=script)


def render_unlock_center(vvip=None):
    """解锁中心：入口守卫（?from 必填，拍板 #1）→ 答题 → 全对发凭证。

    M3：题目由解锁服务出（/​_unlock/quiz，**不含答案**），判分也在服务
    （/​_unlock/answer）——答案从此不进前端 bundle。服务不在/未装时显示
    「服务暂不可用」屏，部署顺序因此无耦合（前端先上不炸）。
    """
    body = """
<div id="s-guard" class="screen">
  <h1>解锁中心</h1>
  <div class="notice">这条路是<b>隐藏入口的终点</b>——先去读公开文章，遇到
  &#128273; 徽标点「从这里进去」，才能开始解锁。</div>
  <p class="desc">（找入口不需要技巧：它藏在某一篇公开文章的正文结尾，每周换一篇。）</p>
</div>
<div id="s-quiz" class="screen">
  <h1>解锁中心<small class="status-chip" id="from-chip"></small></h1>
  <p class="desc">共 <b id="q-total"></b> 题，题目逐张出现。答完本轮才进入下一步；答错可重抽重答。</p>
  <div class="quiz-progress"><b id="q-now">1</b> / <span id="q-total2"></span></div>
  <form id="quiz-form" onsubmit="return false;"></form>
  <div class="quiz-opts">
    <button id="btn-next">回答这一题</button>
    <button id="btn-submit" style="display:none">提交本轮答案</button>
    <button id="btn-reroll" class="alt" style="display:none">答错了，重抽一轮</button>
  </div>
  <div id="quiz-result" class="notice" style="display:none"></div>
</div>
<div id="s-done" class="screen">
  <h1>已解锁 ✓</h1>
  <p>凭证由解锁服务签发，已写进这个浏览器。<a href="/vip/">去精华系列 →</a></p>
  <div class="notice">凭证 30 天有效，过期重答即可；吊销以服务端为准。
  入口来源：<span id="done-from"></span>。</div>
</div>
<div id="s-pay" class="screen">
  <h1>资格已通过 ✓ <small class="status-chip" id="pay-tier-chip">最后一步：支付解锁</small></h1>
  <p class="desc" id="pay-desc">你已答对全部题目。扫码付款后回来申报，站长对账批准即可当场解锁。</p>
  <div class="notice" id="vvip-brief" style="display:none">
    你解锁的是 <b>VVIP · 工程项目开发</b>：批准后站长会把你的 GitHub 用户名
    邀请进 Organization，私有仓库即刻可见。</div>
  <div style="display:flex;gap:20px;justify-content:center;margin:18px 0;flex-wrap:wrap">
    <figure style="margin:0;text-align:center">
      <img src="/medias/reward/weixin.jpg" alt="微信收款码"
           style="width:200px;border:1px solid #ddd8c8;border-radius:6px">
      <figcaption style="font-size:.85rem;color:#666f66">微信支付</figcaption>
    </figure>
    <figure style="margin:0;text-align:center">
      <img src="/medias/reward/zhifubao.jpg" alt="支付宝收款码"
           style="width:200px;border:1px solid #ddd8c8;border-radius:6px">
      <figcaption style="font-size:.85rem;color:#666f66">支付宝</figcaption>
    </figure>
  </div>
  <div class="notice">
    <b>第 1 步</b>：付款后在下面申报（渠道 + 转账单号）。<br>
    <b>第 2 步</b>：等站长对账批准（通常当天）。<br>
    <b>第 3 步</b>：批准后回到本页，输入同一单号——当场解锁，本次访问内有效。
  </div>
  <p id="gh-row" style="margin:14px 0;display:none">
    <input id="github-user" placeholder="GitHub 用户名（邀请发到这里）"
       style="padding:8px 12px;border:1px solid #c9c2ae;border-radius:6px;width:60%%">
  </p>
  <p style="margin:14px 0">
    <label><input type="radio" name="pay-channel" value="alipay" checked> 支付宝</label>&nbsp;
    <label><input type="radio" name="pay-channel" value="wechat"> 微信</label>&nbsp;
    <input id="pay-ref" placeholder="转账单号（支付记录里可查）"
       style="padding:8px 12px;border:1px solid #c9c2ae;border-radius:6px;width:52%%">
    <button id="btn-claim" style="padding:8px 16px;border:1px solid #0d6d6d;"
      class="quiz-opts">提交申报</button>
  </p>
  <p style="margin:6px 0">
    <input id="check-ref" placeholder="已申报过？输入单号查询"
       style="padding:8px 12px;border:1px solid #c9c2ae;border-radius:6px;width:52%%">
    <button id="btn-check" style="padding:8px 16px;border:1px solid #0d6d6d;"
      class="quiz-opts">查询解锁</button>
  </p>
  <div id="pay-result" class="notice" style="display:none"></div>
  <p class="desc"><a href="/vip/">← 返回精华系列</a></p>
</div>
<div id="s-down" class="screen">
  <h1>解锁服务暂不可用</h1>
  <div class="notice">出题/判分的服务端这会儿没应答（可能还没安装，或临时重启）。
  稍后再来；如果持续不可用，说明运维还没装解锁服务——见仓库
  <code>tools/vip-unlock-service/README.md</code>。</div>
  <p class="desc"><a href="/vip/">← 返回精华系列</a></p>
</div>
<script>
function show(id){['s-guard','s-quiz','s-done','s-pay','s-down'].forEach(function(s){
  document.getElementById(s).classList.toggle('on', s===id);});}
function pickN(arr,n){var c=arr.slice();for(var i=c.length-1;i>0;i--){
  var j=Math.floor(Math.random()*(i+1));var t=c[i];c[i]=c[j];c[j]=t;}return c.slice(0,n);}
var ROUND=[],STEP=0;
function renderQuiz(){
  ROUND=pickN(QUESTIONS,PICK);STEP=0;
  document.getElementById('q-total').textContent=ROUND.length;
  document.getElementById('q-total2').textContent=ROUND.length;
  document.getElementById('btn-reroll').style.display='none';
  document.getElementById('quiz-result').style.display='none';
  renderStep();
}
function renderStep(){
  var q=ROUND[STEP],f=document.getElementById('quiz-form');
  document.getElementById('q-now').textContent=STEP+1;
  document.getElementById('btn-next').style.display=STEP===ROUND.length-1?'none':'inline-block';
  document.getElementById('btn-submit').style.display=STEP===ROUND.length-1?'inline-block':'none';
  f.innerHTML='';
  var d=document.createElement('div');d.className='quiz-q';
  var h='<p><b>第 '+(STEP+1)+' 题</b><br>'+q.stem+'</p>';
  q.options.forEach(function(o,oi){
    h+='<label><input type="radio" name="q'+STEP+'" value="'+oi+'"> '+o+'</label>';});
  h+='<p class="quiz-nav-tip">选择答案后，再点下方按钮进入下一题。</p>';
  d.innerHTML=h;f.appendChild(d);
  d.addEventListener('change',function(){
    d.querySelectorAll('label').forEach(function(x){x.classList.remove('checked')});
    var checked=d.querySelector('input:checked');if(checked)checked.closest('label').classList.add('checked');
  });
}
function nextStep(){
  var sel=document.querySelector('input[name="q'+STEP+'"]:checked');
  var box=document.getElementById('quiz-result');
  if(!sel){box.style.display='block';box.textContent='先回答这一题，才能进入下一题。';return;}
  box.style.display='none';STEP++;renderStep();
}
var TIER='vip';
function storeFull(j, sessionOnly){
  var store = sessionOnly ? sessionStorage : localStorage;
  try{store.setItem('%(token)s',j.token);
      store.setItem('%(vipkey)s',j.key);
      if(j.watermark)store.setItem('%(wm)s',j.watermark);}catch(e){}
  document.getElementById('done-from').textContent=FROM||'(未知)';
  show('s-done');
}
function grade(){
  var round=ROUND.map(function(q,qi){
    var sel=document.querySelector('input[name="q'+qi+'"]:checked');
    return {id:q.id, choice: sel?Number(sel.value):-1};});
  fetch('/_unlock/answer',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({round:round})}).then(function(r){
      if(r.status===429)throw new Error('rate');
      return r.json().then(function(j){j._status=r.status;return j;});})
    .then(function(j){
      if(j._status===200&&j.ok){
        if(j.payment_required){applyTier();show('s-pay');return;}
        storeFull(j,false);return;}
      var box=document.getElementById('quiz-result');
      box.style.display='block';
      if(j._status===403){
        box.innerHTML='有 '+j.wrong.length+' 题不对。回公开文章把出处读透再战——'
          +'答案都能在站上读到。';
        document.getElementById('btn-reroll').style.display='inline-block';
      }else{
        box.innerHTML='服务返回异常（'+j._status+'），稍后再试。';
      }})
    .catch(function(){show('s-down');});
}
function payRef(id){
  var ref=document.getElementById(id).value.trim();
  var box=document.getElementById('pay-result');
  if(!ref){box.style.display='block';box.textContent='先填转账单号。';return;}
  return {ref:ref, box:box};
}
function applyTier(){
  if(TIER!=='vvip')return;
  document.getElementById('pay-tier-chip').textContent='最后一步：支付解锁 VVIP';
  document.getElementById('pay-desc').textContent=
    '你已答对全部题目。VVIP 的解锁物是私有 GitHub 仓库 + Organization 邀请。';
  document.getElementById('vvip-brief').style.display='block';
  document.getElementById('gh-row').style.display='block';
}
function claim(){
  var p=payRef('pay-ref'); if(!p)return;
  var ch=document.querySelector('input[name="pay-channel"]:checked').value;
  var body={channel:ch, ref:p.ref, tier:TIER};
  if(TIER==='vvip'){
    var gh=document.getElementById('github-user').value.trim();
    if(!gh){p.box.style.display='block';p.box.textContent='先填 GitHub 用户名——邀请发到这里。';return;}
    body.github_user=gh;
  }
  fetch('/_unlock/pay/claim',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify(body)}).then(function(r){
      return r.json().then(function(j){j._status=r.status;return j;});})
    .then(function(j){
      p.box.style.display='block';
      if(j._status===200&&j.ok){
        if(j.status==='approved'){
          p.box.innerHTML='这个单号已批准——点「查询解锁」当场开通。';
        }else{
          p.box.innerHTML='申报成功，等待站长对账批准。批准后回到本页，'
            +'在「查询解锁」里输入同一单号即可当场开通。';
        }
      }else{p.box.textContent='申报失败（'+j._status+'），稍后再试。';}})
    .catch(function(){p.box.style.display='block';
      p.box.textContent='网络异常，稍后再试。';});
}
function checkRef(){
  var p=payRef('check-ref'); if(!p)return;
  fetch('/_unlock/pay/check',{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({ref:p.ref})}).then(function(r){
      return r.json().then(function(j){j._status=r.status;return j;});})
    .then(function(j){
      if(j._status===200&&j.ok&&j.status==='approved'){
        p.box.style.display='block';
        if(j.tier==='vvip'){
          p.box.innerHTML='已批准——Organization <b>'+ (j.org||'(org)') +
            '</b> 的邀请将发往 GitHub 用户 <b>'+(j.github_user||'?')+
            '</b>，请留意 GitHub 通知/邮箱。私仓即刻可见。';
          return;}
        p.box.textContent='已批准——正在开通…';
        storeFull(j,true);  /* 付款通道的凭证只活本次会话 */
        return;}
      p.box.style.display='block';
      if(j._status===404){
        p.box.textContent='没有这个单号的申报——先「提交申报」。';}
      else if(j.status==='pending'){
        p.box.textContent='还没批准——站长对账中，稍后再来查。';}
      else{p.box.textContent='查询失败（'+j._status+'），稍后再试。';}})
    .catch(function(){p.box.style.display='block';
      p.box.textContent='网络异常，稍后再试。';});
}
var QUESTIONS=[],PICK=3,FROM=null;
(function(){
  FROM=new URLSearchParams(location.search).get('from');
  TIER=new URLSearchParams(location.search).get('tier')||'vip';
  if(!FROM){show('s-guard');return;}
  document.getElementById('from-chip').textContent='入口：'+FROM+(TIER==='vvip'?' · VVIP':'');
  fetch('/_unlock/quiz').then(function(r){
      if(!r.ok)throw new Error('bad status');return r.json();})
    .then(function(q){
      QUESTIONS=q.questions||[];PICK=q.pick||3;
      show('s-quiz');renderQuiz();
      document.getElementById('btn-next').onclick=nextStep;
      document.getElementById('btn-submit').onclick=grade;
      document.getElementById('btn-reroll').onclick=renderQuiz;
      document.getElementById('btn-claim').onclick=claim;
      document.getElementById('btn-check').onclick=checkRef;})
    .catch(function(){show('s-down');});
})();
</script>
""" % {"token": VIP_TOKEN, "vipkey": VIP_KEY, "wm": VIP_WM}
    crumb = "<a href=\"/vip/\">← 返回精华系列</a> · <a href=\"/\">返回主站</a>"
    return _page("解锁中心", "精华系列解锁中心：答题全对即解锁。",
                 body, noindex=True, crumb=crumb)


def main(argv=None):
    ap = argparse.ArgumentParser(description="直出 /vip/ 静态页并注入隐藏入口（M2）")
    ap.add_argument("--vip-dir", default="vip", help="私有仓检出目录（默认 vip）")
    ap.add_argument("--out", default="public/vip", help="vip 产物目录（默认 public/vip）")
    ap.add_argument("--site-dir", default="public",
                    help="站点产物根（寻宝注入的池子，默认 public）")
    ap.add_argument("--period", default=None,
                    help="寻宝期号（默认当前 UTC 日期；测试与复现用）")
    ap.add_argument("--no-badge", action="store_true", help="跳过隐藏入口注入")
    ap.add_argument("--gen-key", action="store_true",
                    help="内容密钥缺失时生成一把（本地初始化用）")
    args = ap.parse_args(argv)

    vip_dir = Path(args.vip_dir)
    if not vip_dir.is_dir():
        print("错误：找不到 {} —— 私有仓没检出在本机（git clone "
              "git@github.com:growduai/vip.git ./vip）。不静默跳过：一次部署"
              "悄悄丢掉整个精华区比构建红严重得多。".format(vip_dir))
        return 2

    key, _ = load_key(vip_dir, gen=args.gen_key)
    out = Path(args.out)

    index_doc = None
    index_path = vip_dir / "_index.md"
    if index_path.is_file():
        index_doc = parse_article(index_path)

    articles = collect(vip_dir)
    vvip = {"enabled": False}
    vvip_path = vip_dir / "vvip.json"
    if vvip_path.is_file():
        try:
            vvip = json.loads(vvip_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise SystemExit("错误：{} 不是合法 JSON：{}".format(vvip_path, exc))
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text(render_landing(articles, index_doc, vvip),
                                    encoding="utf-8")

    (out / "unlock").mkdir(parents=True, exist_ok=True)
    (out / "unlock" / "index.html").write_text(render_unlock_center(vvip),
                                               encoding="utf-8")

    n_pages = 2
    for art in articles:
        page_dir = out / "read" / art["group"] / art["slug"]
        page_dir.mkdir(parents=True, exist_ok=True)
        (page_dir / "index.html").write_text(render_locked(art, key, vvip),
                                             encoding="utf-8")
        n_pages += 1
    print("精华页直出：文章 {}（落地页 + 解锁中心 + 阅读页共 {}）→ {}".format(
        len(articles), n_pages, out))

    if args.no_badge:
        print("隐藏入口注入：已按 --no-badge 跳过。")
        return 0
    site = Path(args.site_dir)
    pool = article_pool(site)
    period = args.period or current_period()
    target = pick_article_for_period(pool, period)
    # 注入清单：运维可见性 + 排障的地面真相（线上能直接查这期埋在哪）。
    (out / "gate.json").write_text(json.dumps({
        "period": period, "pool_size": len(pool), "target": target,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # 共享资产：story.html 是真正的剧情卡；story.js 是每个文章页都要有的
    # 轻量调度器。目标在访客本地随机轮换——每次出现后立刻换到另一篇。
    vvip_target_path = pick_article_for_period(pool, period + "-vvip")
    if vvip_target_path == target:
        # 极小概率抽到同一篇时，强制错开，避免两个卡片叠在同一页。
        idx = pool.index(target)
        vvip_target_path = pool[(idx + 1) % len(pool)]
    (out / "story.html").write_text(_badge_variant("vip"), encoding="utf-8")
    (out / "story-vvip.html").write_text(_badge_variant("vvip"), encoding="utf-8")
    (out / "story.js").write_text(_STORY_BOOTSTRAP_TEMPLATE, encoding="utf-8")
    paths = ["/" + p.replace("index.html", "") for p in pool]
    manifest = {
        "period": period,
        "vip": {"target": "/" + target.replace("index.html", ""), "pool": paths},
        "vvip": {"target": "/" + vvip_target_path.replace("index.html", ""), "pool": paths},
        # 兼容旧调试入口。
        "target": "/" + target.replace("index.html", ""),
        "pool": paths,
    }
    (out / "story-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8")
    (out / "gate.json").write_text(json.dumps({
        "period": period, "pool_size": len(pool),
        "vip": "/" + target.replace("index.html", ""),
        "vvip": "/" + vvip_target_path.replace("index.html", ""),
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    import re
    injected = 0
    for rel in pool:
        page_path = site / rel
        text = page_path.read_text(encoding="utf-8")
        # 清掉旧版整段徽标，避免一次部署里同时存在重卡和轻量调度器。
        text = re.sub(r'<div id="vip-gate".*?</script></div>', '', text,
                      flags=re.S)
        if 'id="vip-story-root"' not in text:
            anchor = '<div class="tag_share"'
            if text.count(anchor) != 1:
                raise SystemExit("错误：{} 的 tag_share 锚点出现 {} 次（应为 1）——"
                                 "页面结构变了，注入不敢下手。".format(rel, text.count(anchor)))
            from_path = "/" + rel.replace("index.html", "")
            text = text.replace(anchor, _STORY_LOADER_TEMPLATE.replace("{frm}", _e(from_path)) + anchor, 1)
            injected += 1
        page_path.write_text(text, encoding="utf-8")
    print("隐藏入口注入：{} 篇文章装上轻量调度器（新增 {}）；VIP 首篇 {}，VVIP 首篇 {}，后续均本地随机轮换".format(
        len(pool), injected, manifest["vip"]["target"], manifest["vvip"]["target"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
