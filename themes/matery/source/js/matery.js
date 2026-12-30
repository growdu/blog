$(function () {
    /**
     * 添加文章卡片hover效果.
     */
    let articleCardHover = function () {
        let animateClass = 'animated pulse';
        $('article .article').hover(function () {
            $(this).addClass(animateClass);
        }, function () {
            $(this).removeClass(animateClass);
        });
    };
    articleCardHover();

    /*菜单切换*/
    $('.sidenav').sidenav();

    /* 2026-11-18：首页文章区（三个 tab）整块删掉了，tabs 的初始化随之退休。
     *
     * 留着它也无害（选不到 ``.home-tabs .tabs`` 就什么都不做），但那是一段
     * 指向已经不存在的界面的死代码 —— 下次有人看到 ``ul.tabs`` 会以为首页
     * 还有那三个面板。
     */

    /* 修复文章卡片 div 的宽度. */
    let fixPostCardWidth = function (srcId, targetId) {
        let srcDiv = $('#' + srcId);
        if (srcDiv.length === 0) {
            return;
        }

        let w = srcDiv.width();
        if (w >= 450) {
            w = w + 21;
        } else if (w >= 350 && w < 450) {
            w = w + 18;
        } else if (w >= 300 && w < 350) {
            w = w + 16;
        } else {
            w = w + 14;
        }
        $('#' + targetId).width(w);
    };

    /**
     * 修复footer部分的位置，使得在内容比较少时，footer也会在底部.
     */
    let fixFooterPosition = function () {
        $('.content').css('min-height', window.innerHeight - 165);
    };

    /**
     * 修复样式.
     */
    let fixStyles = function () {
        fixPostCardWidth('navContainer');
        fixPostCardWidth('artDetail', 'prenext-posts');
        fixFooterPosition();
    };
    fixStyles();

    /*调整屏幕宽度时重新设置文章列的宽度，修复小间距问题*/
    $(window).resize(function () {
        fixStyles();
    });

    /*初始化瀑布流布局(仅在 masonry 可用时)*/
    if (typeof $.fn.masonry === 'function') {
        $('#articles').masonry({
            itemSelector: '.article'
        });
    }

    window.AOS?.init({
        easing: 'ease-in-out-sine',
        duration: 700,
        delay: 100
    });

    /*文章内容详情的一些初始化特性*/
    let articleInit = function () {
        // Keep learning navigation and in-page anchors in the same tab.
        $('.post-page #articleContent a[href]:not([href^="#"])').attr('target', '_blank');

        $('#articleContent img').each(function () {
            let imgPath = $(this).attr('src');
            $(this).wrap('<div class="img-item" data-src="' + imgPath + '" data-sub-html=".caption"></div>');
            // 图片添加阴影
            $(this).addClass("img-shadow img-margin");
            // 图片添加字幕
            let alt = $(this).attr('alt');
            let title = $(this).attr('title');
            let captionText = "";
            // 如果alt为空，title来替
            if (alt === undefined || alt === "") {
                if (title !== undefined && title !== "") {
                    captionText = title;
                }
            } else {
                captionText = alt;
            }
            // 字幕不空，添加之
            if (captionText !== "") {
                let captionDiv = document.createElement('div');
                captionDiv.className = 'caption';
                let captionEle = document.createElement('b');
                captionEle.className = 'center-caption';
                captionEle.innerText = captionText;
                captionDiv.appendChild(captionEle);
                this.insertAdjacentElement('afterend', captionDiv)
            }
        });
        $('#articleContent, #myGallery').lightGallery?.({
            selector: '.img-item',
            // 启用字幕
            subHtmlSelectorRelative: true
        });

        // progress bar init
        const progressElement = window.document.querySelector('.progress-bar');
        if (progressElement && typeof ScrollProgress !== 'undefined') {
            new ScrollProgress((x, y) => {
                progressElement.style.width = y * 100 + '%';
            });
        }
    };
    articleInit();

    $('.modal').modal();

    /*回到顶部*/
    $('#backTop').click(function () {
        $('body,html').animate({scrollTop: 0}, 400);
        return false;
    });

    /*监听滚动条位置*/
    let $nav = $('#headNav');
    let $backTop = $('.top-scroll');
    // 当页面处于文章中部的时候刷新页面，因为此时无滚动，所以需要判断位置,给导航加上绿色。
    showOrHideNavBg($(window).scrollTop());
    $(window).scroll(function () {
        /* 回到顶部按钮根据滚动条的位置的显示和隐藏.*/
        let scroll = $(window).scrollTop();
        showOrHideNavBg(scroll);
    });

    function showOrHideNavBg(position) {
        let showPosition = 100;
        if (position < showPosition) {
            $nav.addClass('nav-transparent');
            $backTop.slideUp(300);
        } else {
            $nav.removeClass('nav-transparent');
            $backTop.slideDown(300);
        }
    }

    	
	$(".nav-menu>li").hover(function(){
		$(this).children('ul').stop(true,true).show();
		 $(this).addClass('nav-show').siblings('li').removeClass('nav-show');
		
	},function(){
		$(this).children('ul').stop(true,true).hide();
		$('.nav-item.nav-show').removeClass('nav-show');
	})
	
    $('.m-nav-item>a').on('click',function(){
            if ($(this).next('ul').css('display') == "none") {
                $('.m-nav-item').children('ul').slideUp(300);
                $(this).next('ul').slideDown(100);
                $(this).parent('li').addClass('m-nav-show').siblings('li').removeClass('m-nav-show');
            }else{
                $(this).next('ul').slideUp(100);
                $('.m-nav-item.m-nav-show').removeClass('m-nav-show');
            }
    });

    // 初始化加载 tooltipped.
    $('.tooltipped').tooltip();
});

// 2026-12-13：邮箱/QQ 联系方式「点击展示 + 可复制」——
// 页脚/封面/关于页的邮箱与 QQ 图标（social-link.ejs 里的 .contact-copy），
// 以及关于页正文「联系方式」小节里的同款文本，共用这一套委托处理：
// 点击弹 toast 展示完整地址/号码，toast 里的「复制」按钮写入剪贴板。
var CONTACT_TOAST = null;

function contactCopyText(text) {
    // clipboard API 需要安全上下文（https / localhost），不满足就走 execCommand 兜底。
    if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text);
        return;
    }
    var ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.left = '-9999px';
    document.body.appendChild(ta);
    ta.select();
    try {
        document.execCommand('copy');
    } catch (e) {}
    document.body.removeChild(ta);
}

$(document).on('click', '.contact-copy', function () {
    var value = String($(this).attr('data-copy') || '').trim();
    if (!value) {
        return;
    }
    var label = $(this).attr('data-copy-label') || '联系方式';
    // 连点不同图标时把上一条收掉，toast 不叠罗汉。
    if (CONTACT_TOAST) {
        CONTACT_TOAST.dismiss();
        CONTACT_TOAST = null;
    }
    // 直接搭 DOM 节点交给 unsafeHTML，值不用做 HTML 转义；materialize 1.2.1
    // 的 html: 选项已废弃（会打 console.warn），这里用新选项。
    var row = document.createElement('span');
    row.appendChild(document.createTextNode(label + '：' + value));
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn-flat toast-action contact-copy-btn';
    btn.setAttribute('data-copy-value', value);
    btn.appendChild(document.createTextNode('复制'));
    row.appendChild(btn);
    CONTACT_TOAST = M.toast({ unsafeHTML: row, displayLength: 5000 });
});

$(document).on('click', '.contact-copy-btn', function () {
    contactCopyText($(this).attr('data-copy-value'));
    var toastEl = $(this).closest('.toast')[0];
    var inst = toastEl && M.Toast.getInstance(toastEl);
    if (inst) {
        inst.dismiss();
    }
    CONTACT_TOAST = null;
    M.toast({ text: '已复制到剪贴板', displayLength: 2000 });
});

//黑夜模式提醒开启功能
setTimeout(function () {
    if ((new Date().getHours() >= 19 || new Date().getHours() < 7) && !$('body').hasClass('DarkMode')) {
        let toastHTML = '<span style="color:#97b8b2;border-radius: 10px;>' + '<i class="fa fa-bell" aria-hidden="true"></i>晚上使用深色模式阅读更好哦。(ﾟ▽ﾟ)</span>'
        M.toast({ html: toastHTML })
    }
}, 2200);

//黑夜模式判断
if (localStorage.getItem('isDark') === '1') {
    document.body.classList.add('DarkMode');
    $('#sum-moon-icon').addClass("fa-sun").removeClass('fa-moon')
} else {
    document.body.classList.remove('DarkMode');
    $('#sum-moon-icon').removeClass("fa-sun").addClass('fa-moon')
}
