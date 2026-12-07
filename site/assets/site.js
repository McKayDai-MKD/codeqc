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
       改成"取离视口上沿最近且已经进入的章节"，和人的阅读直觉一致。 */
  var links = Array.prototype.slice.call(document.querySelectorAll('.nav a'));
  var pairs = links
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
      pairs.forEach(function (p) {
        p.a.classList.toggle('on', p === current);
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
