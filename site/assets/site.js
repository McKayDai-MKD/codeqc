/* codeqc 官网交互
   ─────────────────────────────────────────────
   只做四件事：菜单、复制、滚动高亮、面板数字微动。
   不引入任何框架 —— 一个官网不值得 200KB 运行时。 */

(function () {
  'use strict';

  /* ── 1. 移动端菜单 ── */
  var burger = document.getElementById('burger');
  var nav = document.getElementById('nav');

  if (burger && nav) {
    burger.addEventListener('click', function () {
      var open = nav.classList.toggle('open');
      burger.setAttribute('aria-expanded', open ? 'true' : 'false');
    });

    // 点了导航项就收起，不然会挡住内容
    nav.addEventListener('click', function (e) {
      if (e.target.tagName === 'A') {
        nav.classList.remove('open');
        burger.setAttribute('aria-expanded', 'false');
      }
    });
  }

  /* ── 1b. 桌面下拉组（2026-12-09 导航重构后新增）──
     行为按用户预期来，不按"能跑就行"来：
     - 悬停即开（桌面惯性），点击也能开（触屏笔电）
     - 移到别的组，上一个立刻关 —— 否则会同时开着两个
     - 点面板外 / 按 Esc / 点链接跳转，都关
     - 关闭时把 aria-expanded 复位，屏幕阅读器不会读到"常开" */
  var groups = Array.prototype.slice.call(document.querySelectorAll('.nav-grp'));

  function closeAllGroups(except) {
    groups.forEach(function (g) {
      if (g !== except) {
        g.classList.remove('open');
        var b = g.querySelector('.nav-btn');
        if (b) b.setAttribute('aria-expanded', 'false');
      }
    });
  }

  groups.forEach(function (g) {
    var btn = g.querySelector('.nav-btn');
    if (!btn) return;
    var hoverTimer = null;

    function open() {
      closeAllGroups(g);
      g.classList.add('open');
      btn.setAttribute('aria-expanded', 'true');
    }
    function close() {
      g.classList.remove('open');
      btn.setAttribute('aria-expanded', 'false');
    }

    // 悬停：离开时留一点延迟，鼠标斜着移到面板上不会误关
    g.addEventListener('mouseenter', function () {
      if (hoverTimer) { clearTimeout(hoverTimer); hoverTimer = null; }
      open();
    });
    g.addEventListener('mouseleave', function () {
      hoverTimer = setTimeout(close, 140);
    });

    btn.addEventListener('click', function (e) {
      e.preventDefault();
      if (g.classList.contains('open')) close(); else open();
    });

    // 点面板里的链接：跳转后关闭
    g.querySelectorAll('.nav-menu a').forEach(function (a) {
      a.addEventListener('click', function () { close(); });
    });
  });

  document.addEventListener('click', function (e) {
    if (!e.target.closest || !e.target.closest('.nav-grp')) closeAllGroups(null);
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') closeAllGroups(null);
  });

  /* ── 2. 复制安装命令 ──
     失败也要给反馈：http 环境（非 localhost）下 clipboard API 不可用，
     现场人员很可能就是在内网开着 http 看这个页面。 */
  var copyBtn = document.getElementById('copyBtn');
  var cmd = document.getElementById('cmd');

  if (copyBtn && cmd) {
    copyBtn.addEventListener('click', function () {
      // 页面上是缩写，复制要拿完整命令
      var text = cmd.dataset.full || cmd.textContent;

      function done(ok) {
        copyBtn.textContent = ok ? '已复制' : '手动选';
        copyBtn.style.color = ok ? 'var(--c-signal)' : 'var(--c-warn)';
        setTimeout(function () {
          copyBtn.textContent = '复制';
          copyBtn.style.color = '';
        }, 1600);
      }

      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text).then(
          function () { done(true); },
          function () { done(false); }
        );
      } else {
        // 降级：选中，让用户自己 Ctrl+C
        try {
          var r = document.createRange();
          r.selectNodeContents(cmd);
          var s = window.getSelection();
          s.removeAllRanges();
          s.addRange(r);
          done(false);
        } catch (e) {
          done(false);
        }
      }
    });
  }

  /* ── 3. 滚动时高亮当前章节 ──
     ★ 为什么不用 IntersectionObserver 的窄条判定：
       实测发现，点菜单跳转后，过渡动画还在跑的那一瞬间 DOM 位置是中间态，
       observer 会把"路过的"章节判成当前章节 —— 出现过点"对比"高亮成"已知限制"。
       改成"取离视口上沿最近且已经进入的章节"，和人的阅读直觉一致。

     ★ 导航改成下拉后的调整（2026-12-09）：
       子菜单里的链接高亮**没有意义**——面板是关着的，看不见。
       所以要高亮的是**组按钮**：当前章节属于哪个组，那个组的按钮就亮。
       直链（文档 / 快速开始）保持原来的自身高亮。 */
  var allLinks = Array.prototype.slice.call(document.querySelectorAll('.nav-menu a, .nav-flat'));

  var pairs = allLinks
    .map(function (a) {
      var id = a.getAttribute('href');
      return (id && id.charAt(0) === '#') ? { a: a, s: document.querySelector(id) } : null;
    })
    .filter(function (x) { return x && x.s; });

  if (pairs.length) {
    var ticking = false;

    function syncNav() {
      ticking = false;
      // 以顶栏下方 80px 作为"读到这里了"的分界线
      var line = 80;
      var current = pairs[0];
      for (var i = 0; i < pairs.length; i++) {
        var rect = pairs[i].s.getBoundingClientRect();
        if (rect.top <= line) current = pairs[i];
      }

      // 页面上的链接自身高亮（只有直链看得见，子菜单项亮着也无害）
      pairs.forEach(function (p) {
        p.a.classList.toggle('on', p === current);
      });

      // 组按钮高亮：当前章节所属的那个组
      var activeGrp = current.a.closest ? current.a.closest('.nav-grp') : null;
      groups.forEach(function (g) {
        var b = g.querySelector('.nav-btn');
        if (b) b.classList.toggle('on', g === activeGrp);
      });
    }

    window.addEventListener('scroll', function () {
      if (!ticking) {
        ticking = true;
        requestAnimationFrame(syncNav);
      }
    }, { passive: true });

    syncNav();
  }

  /* ── 4. 面板数字微动 ──
     不是为了炫技：产线界面上数字在跳，是"设备在干活"的直观信号。
     这里只做轻微跳动，不做假动画（3 秒一次，幅度 1~3ms）。 */
  var vMs = document.getElementById('vMs');
  var vSeq = document.getElementById('vSeq');

  if (vMs && vSeq && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
    setInterval(function () {
      // 902 ± 5ms，和实测的 903.4 平均耗时一致
      vMs.textContent = String(902 + Math.floor(Math.random() * 9) - 4);
    }, 3000);
  }

  /* ── 5. 年份自动更新（页脚版权不要写死） ── */
  var y = new Date().getFullYear();
  document.querySelectorAll('.js-year').forEach(function (el) {
    el.textContent = y;
  });
})();
