/* codeqc UI 逻辑
 *
 * 设计取舍：
 *   1. 轮询 500ms，不用 WebSocket —— 产线要的是「秒级」，不是毫秒级。
 *      而且断线重连逻辑简单得多（下一次轮询自动恢复）。
 *   2. 断了要有明显提示，但**不能中断显示上一个结果** ——
 *      操作工看到的最后状态应该是能用的，不是一片空白。
 *   3. 所有业务字段来自后端，前端不硬编码规则。
 */

(function () {
  'use strict';

  const POLL_MS = 500;
  const $ = (id) => document.getElementById(id);

  let consecutiveErrors = 0;
  let lastGoodState = null;

  // ══ 通用请求 ══
  async function api(path, opts) {
    const r = await fetch(path, Object.assign({ cache: 'no-store' }, opts || {}));
    if (!r.ok) throw new Error('HTTP ' + r.status);
    return await r.json();
  }

  async function post(path, body) {
    return await api(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
  }

  // ══ 渲染 ══
  function renderClock() {
    const d = new Date();
    const p = (n) => String(n).padStart(2, '0');
    $('clock').textContent = p(d.getHours()) + ':' + p(d.getMinutes());
  }
  setInterval(renderClock, 1000);
  renderClock();

  function render(s) {
    lastGoodState = s;

    // 顶栏
    $('pipeName').textContent = '配方：' + (s.pipeline || '—');

    const st = $('status');
    if (!s.running) {
      st.dataset.s = 'off'; $('statusText').textContent = '已停止';
    } else if (s.paused) {
      st.dataset.s = 'pause'; $('statusText').textContent = '已暂停';
    } else if (s.stats.errors > 0 && s.stats.last_error) {
      st.dataset.s = 'err'; $('statusText').textContent = '有故障';
    } else {
      st.dataset.s = 'run'; $('statusText').textContent = '运行中';
    }

    // 判定块
    const v = s.verdict;
    const box = $('verdict');
    if (!v) {
      box.dataset.state = 'idle';
      $('verdictCode').textContent = s.paused ? '暂停' : '—';
      $('verdictSub').textContent = s.paused ? '点下方「继续」恢复检测' : '等待第一件产品';
      $('verdictMeta').textContent = '';
    } else {
      box.dataset.state = v.ok ? 'ok' : 'ng';
      $('verdictCode').textContent = v.ok ? 'OK' : 'NG';
      $('verdictSub').textContent = v.ok ? '合格' : (v.reason || '不合格');
      const parts = [];
      parts.push('第 ' + fmtNum(s.stats.frames) + ' 件');
      if (v.elapsed_ms) parts.push(Math.round(v.elapsed_ms) + ' ms');
      if (!v.ok && v.ng_fields && v.ng_fields.length) {
        parts.push('不过：' + v.ng_fields.join('、'));
      }
      $('verdictMeta').textContent = parts.join(' · ');
    }

    // 统计
    const x = s.stats;
    $('statTotal').textContent = fmtNum(x.frames);
    $('statNg').textContent = fmtNum(x.ng);
    $('statRate').textContent = x.frames
      ? ((1 - x.ng_rate) * 100).toFixed(1) + '%' : '—';
    $('statAvg').textContent = x.avg_ms ? Math.round(x.avg_ms) + ' ms' : '—';
    $('statFps').textContent = x.fps ? (x.fps * 60).toFixed(0) + ' 件/分' : '—';
    $('statTrig').textContent = shortTrigger(s.trigger_source);

    // 合格率条
    const bar = $('rateBar');
    const rate = x.frames ? (1 - x.ng_rate) : 1;
    bar.style.width = (rate * 100).toFixed(1) + '%';
    bar.className = 'bar-fill' + (rate < 0.9 ? ' bad' : rate < 0.98 ? ' warn' : '');

    // 状态提示
    let hint = '设备状态良好';
    if (x.trigger_timeouts > 0 && !x.frames) {
      hint = '⚠ 一直没有触发信号，检查光电开关或 PLC';
    } else if (x.last_error) {
      hint = '⚠ ' + x.last_error.slice(0, 40);
    } else if (x.trigger_timeouts > 3) {
      hint = '⚠ 触发超时 ' + x.trigger_timeouts + ' 次，可能线路接触不良';
    } else if (s.trigger_source === 'TimerTrigger') {
      hint = '⚠ 当前是定时器触发（调试用），产线必须用 PLC 触发';
    }
    $('statHint').textContent = hint;

    // 暂停按钮文案（这是防错设计③：必须能找到「继续」）
    const btn = $('btnPause');
    if (s.paused) {
      btn.textContent = '继续检测';
      btn.className = 'btn paused';
    } else {
      btn.textContent = '暂停';
      btn.className = 'btn btn-warn';
    }
  }

  function shortTrigger(t) {
    const map = {
      'ModbusCoilTrigger': 'PLC 线圈',
      'ManualTrigger': '手动',
      'TimerTrigger': '定时器',
      'FileTrigger': '文件',
    };
    return map[t] || t || '—';
  }

  function fmtNum(n) {
    return (n || 0).toLocaleString('zh-CN');
  }

  // ══ 事件流 ══
  async function pollEvents() {
    try {
      const d = await api('/api/events?limit=30');
      const list = $('events');
      const evs = (d.events || []).slice().reverse();
      $('evCount').textContent = evs.length + ' 条';
      if (!evs.length) {
        list.innerHTML = '<div class="ev"><span class="ev-reason">暂无记录</span></div>';
        return;
      }
      list.innerHTML = evs.map((e) =>
        '<div class="ev ev-clickable" data-ts="' + esc(e.ts || '') + '">' +
          // ★ 这一列只有 60px，放不下 "2026-12-12 11:53:57"（会被压成 3 行）。
          //   事件流看的是"刚发生的"，日期是冗余的 —— 只显示时分秒，
          //   完整时间放 title 里，需要时悬停看。
          '<span class="ev-time" title="' + esc(e.ts || '') + '">' +
            esc(fmtClock(e.ts)) + '</span>' +
          '<span class="ev-tag ' + (e.ok ? 'ok' : 'ng') + '">' +
            (e.ok ? 'OK' : 'NG') + '</span>' +
          '<span class="ev-reason">' + esc(e.reason || '') + '</span>' +
          '<span class="ev-ms">' + Math.round(e.ms || 0) + 'ms</span>' +
        '</div>'
      ).join('');
    } catch (_) { /* 事件流失败不影响主状态 */ }
  }

  /* ══ 判定详情 ══
     存在的理由：原来只有 OK/NG 两个大字。操作工问"这件为什么 NG"，
     界面上答不出来 —— 只能看到结果，看不到依据。
     八维指标早就算出来了，但没地方看，等于白算。 */

  let detailRows = [];
  let detailBaseline = null;

  // 指标中文名。跟后端 quality.py 里的 label 保持一致，
  // 这里再放一份是为了前端不依赖后端返回名字（老记录可能没有）。
  const METRIC_NAMES = {
    contrast_pcs: '印刷对比度 PCS',
    edge_sharpness: '边缘锐度',
    stroke_continuity: '笔画连续性',
    ink_density: '载墨量',
    ocr_confidence: 'OCR 最低置信度',
    char_height_cv: '字符高度一致性',
    position_offset: '位置偏移',
    barcode_grade: '条码可读性',
    illumination_level: '照明水平'
  };

  // 漂移容差。**必须跟 backend baseline.py 的 DRIFT_TOLERANCE 一致** ——
  // 两边不一致会出现「告警没响但详情标红」或反过来的矛盾。
  // 改一处要同步另一处（有测试 tests/test_frontend_parity.py 守着）。
  const DRIFT_TOL = {
    contrast_pcs: 0.12, edge_sharpness: 0.25, stroke_continuity: 0.05,
    ink_density: 0.10, ocr_confidence: 0.05, char_height_cv: 0.30,
    position_offset: 0.50, barcode_grade: 0.15, illumination_level: 0.15
  };

  // 0.0-4.0 → A/B/C/D/F，按 ISO 区间（A≥3.5 / B≥2.5 / C≥1.5 / D≥0.5）
  function gradeLetter(g) {
    if (g >= 3.5) return 'a';
    if (g >= 2.5) return 'b';
    if (g >= 1.5) return 'c';
    if (g >= 0.5) return 'd';
    return 'f';
  }

  // 设备状态项：不参与质量判定，详情里单独标注，
  // 免得操作工看到"照明水平"以为它也是判 NG 的理由。
  const EQUIPMENT_METRICS = { illumination_level: true };

  /* 判断一个键是不是「某项指标的等级」。
     ★ 不能用 k.endsWith('_grade') —— barcode_grade 是**指标名**
       （条码可读性），它天然以 grade 结尾，会被误杀。
       正确判据：去掉 _grade 后是一个已知指标名。
     与后端 record.is_grade_key 保持同一套规则（有测试守着）。 */
  function isGradeKey(k) {
    k = String(k);
    if (k.length <= 6 || k.slice(-6) !== '_grade') return false;
    return Object.prototype.hasOwnProperty.call(METRIC_NAMES, k.slice(0, -6));
  }

  async function loadBaseline() {
    if (detailBaseline !== null) return detailBaseline;
    try {
      const b = await api('/api/baseline');
      detailBaseline = (b && b.found) ? b : false;
    } catch (_) {
      detailBaseline = false;
    }
    return detailBaseline;
  }

  function showDetail(row, baseline) {
    if (!row) return;
    const box = $('modalDetail');
    $('detailTime').textContent = row.ts || '';

    // 判定块
    $('dvCode').textContent = row.ok ? 'OK' : 'NG';
    $('dvCode').className = 'dv-code ' + (row.ok ? 'ok' : 'ng');
    $('dvText').textContent = row.ok
      ? '合格'
      : (row.reason || (row.ng_fields && row.ng_fields.length
          ? '不过：' + row.ng_fields.join('、') : '不合格'));

    // 识别文本
    $('detailText').innerHTML = row.text
      ? '<div class="dt-label">识别文本</div><div class="dt-value mono">' +
        esc(row.text) + '</div>'
      : '<div class="dt-label">识别文本</div><div class="dt-value muted">（没有识别到文字）</div>';

    // 指标表
    const m = row.metrics || {};
    let keys = Object.keys(m);
    const tbody = $('detailMetrics');
    const noBox = $('detailNoMetric');

    if (!keys.length) {
      tbody.innerHTML = '';
      noBox.hidden = false;
      noBox.textContent = '这件没有指标快照。可能是升级前的老记录，' +
        '或当时质量模块未启用。';
      box.hidden = false;
      return;
    }
    noBox.hidden = true;

    // 有基线就显示"对比基线"，没有就不显示那一列（不编假基线）
    const hasBase = !!(baseline && baseline.items);
    $('detailMetricHint').textContent = hasBase
      ? '基线建于 ' + (baseline.built_at || '') + '，' + (baseline.sample_count || 0) + ' 件'
      : '未建基线，无法对比';

    // 排序：**偏差大的排前面** —— 操作工打开详情，第一眼要看到主因。
    // 设备状态项永远放最后（它不是判 NG 的理由）。
    // 等级项 <g>_grade 不单独成行，只用来给对应指标显示等级。
    keys = keys.filter(function (k) { return k.indexOf('_grade') < 0; });

    function driftOf(k) {
      if (!hasBase || !baseline.items[k] ||
          typeof baseline.items[k].p50 !== 'number') return 0;
      const b50 = baseline.items[k].p50;
      if (Math.abs(b50) < 1e-9) return 0;
      return Math.abs((m[k] - b50) / Math.abs(b50));
    }
    keys.sort(function (a, b) {
      const ea = EQUIPMENT_METRICS[a] ? 1 : 0;
      const eb = EQUIPMENT_METRICS[b] ? 1 : 0;
      if (ea !== eb) return ea - eb;         // 设备项沉底
      const da = driftOf(a), db = driftOf(b);
      if (Math.abs(da - db) > 0.005) return db - da;   // 偏差大的在前
      return a < b ? -1 : a > b ? 1 : 0;
    });

    tbody.innerHTML = keys.map(function (k) {
      const v = m[k];
      const name = METRIC_NAMES[k] || k;
      const equip = EQUIPMENT_METRICS[k];
      let cmp = '—';
      let cmpCls = '';
      if (hasBase && baseline.items[k] && typeof baseline.items[k].p50 === 'number') {
        const b50 = baseline.items[k].p50;
        if (Math.abs(b50) > 1e-9) {
          const d = (v - b50) / Math.abs(b50);
          cmp = (d >= 0 ? '+' : '') + (d * 100).toFixed(1) + '%';
          // 偏离超过容差标黄，超过两倍容差标红。
          // 容差取 baseline.py 里同一指标的设定，前端不再自己拍一个数 ——
          // 两边阈值不一致的话，会出现"告警没响但详情标红了"的矛盾。
          const tol = DRIFT_TOL[k] || 0.20;
          const ad = Math.abs(d);
          cmpCls = ad > tol * 2 ? 'cmp-bad' : ad > tol ? 'cmp-warn' : '';
        }
      }
      // 等级：以 <key>_grade 存着（0.0-4.0）。没有就不显示 —
      const g = m[k + '_grade'];
      const gradeTxt = (typeof g === 'number') ? g.toFixed(1) : '—';
      const gradeCls = (typeof g === 'number') ? (' g-' + gradeLetter(g)) : '';
      return '<tr' + (equip ? ' class="equip-row"' : '') + '>' +
        '<td>' + esc(name) +
          (equip ? '<span class="equip-tag">设备</span>' : '') + '</td>' +
        '<td class="mono">' + (typeof v === 'number' ? v.toFixed(3) : esc(String(v))) + '</td>' +
        '<td class="mono' + gradeCls + '">' + gradeTxt + '</td>' +
        '<td class="mono ' + cmpCls + '">' + cmp + '</td>' +
        '</tr>';
    }).join('');

    box.hidden = false;
  }

  async function openDetailByTs(ts) {
    try {
      const rq = await api('/api/recent?limit=200&ng=0');
      const rows = rq.rows || [];
      // 事件流只有秒级时间戳，按字符串相等匹配；找不到就退化成最近一条
      const row = rows.filter(function (r) { return r.ts === ts; })[0] || rows[0];
      const b = await loadBaseline();
      showDetail(row, b);
    } catch (e) {
      console.warn('详情加载失败', e);
    }
  }

  function esc(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  // ══ 主轮询 ══
  async function poll() {
    try {
      const s = await api('/api/state');
      consecutiveErrors = 0;
      render(s);
    } catch (e) {
      consecutiveErrors++;
      // 断线时不清空界面 —— 保留最后一次可用状态，只把状态灯变灰
      $('status').dataset.s = 'off';
      $('statusText').textContent = consecutiveErrors > 3
        ? '连接断开' : '连接中…';
    }
  }

  setInterval(poll, POLL_MS);
  setInterval(pollEvents, 2000);
  poll();
  pollEvents();

  // ══ 按钮 ══
  $('btnPause').onclick = async function () {
    const paused = lastGoodState && lastGoodState.paused;
    try {
      await post(paused ? '/api/resume' : '/api/pause');
      await poll();
    } catch (e) {
      alert('操作失败：' + e.message);
    }
  };

  $('btnSettings').onclick = function () {
    openSettings();
  };

  $('btnSwitch').onclick = function () {
    openSwitch();
  };

  // ══ 切换产品 ══
  async function openSwitch() {
    const box = $('modalSwitch');
    box.hidden = false;
    const grid = $('pipeGrid');
    grid.innerHTML = '<div class="muted">加载中…</div>';
    $('switchWarn').hidden = true;
    try {
      const d = await api('/api/pipelines');
      const cur = d.current;
      grid.innerHTML = (d.pipelines || []).map(function (p) {
        const isCur = p.file === cur;
        return '<div class="pipe-card' + (isCur ? ' active' : '') +
               '" data-file="' + esc(p.file) + '">' +
               '<div>' + esc(p.name) + '</div>' +
               (isCur ? '<div class="tag">当前使用</div>' : '') +
               '</div>';
      }).join('') || '<div class="muted">没有可用的流程文件</div>';

      grid.querySelectorAll('.pipe-card').forEach(function (el) {
        el.onclick = function () {
          if (el.classList.contains('active')) return;
          // 防错设计：切换前先提示在途产品
          $('switchWarn').hidden = false;
          if (el.dataset.confirmed === '1') {
            doSwitch(el.dataset.file);
          } else {
            el.dataset.confirmed = '1';
            el.style.borderColor = 'var(--c-warn)';
            el.querySelector('.tag') ||
              (el.innerHTML += '<div class="tag" style="color:var(--c-warn)">再点一次切换</div>');
          }
        };
      });
    } catch (e) {
      grid.innerHTML = '<div class="muted">加载失败：' + esc(e.message) + '</div>';
    }
  }

  async function doSwitch(file) {
    // 目前后端没有热换流程的接口（Worker 绑定在启动时的路径）。
    // 这里明确告知，而不是假装成功 —— 假成功比没功能更糟。
    alert('切换流程需要重启 Worker（当前版本）。\n\n' +
          '改法：把 pipelines/' + file + ' 设为启动流程，或用「设备设置 → 重载流程」。\n' +
          '已记录为待开发：热切换配方需要配合在途产品保护，见 UI-DESIGN.md。');
    closeModal('modalSwitch');
  }

  // ══ 设置（工程师）══
  let schemaCache = null;

  async function openSettings() {
    // 简单口令，防止操作工乱点。真实部署应改为后端校验。
    const pwd = prompt('请输入工程师密码（默认 mkd2026）：');
    if (pwd === null) return;
    if (pwd !== 'mkd2026') { alert('密码不对'); return; }

    $('modalSettings').hidden = false;
    const body = $('settingsBody');
    body.innerHTML = '<div class="muted">加载中…</div>';
    try {
      schemaCache = schemaCache || await api('/api/schema');
      renderTabs(Object.keys(schemaCache));
      renderForm(Object.keys(schemaCache)[0]);
    } catch (e) {
      body.innerHTML = '<div class="muted">加载失败：' + esc(e.message) + '</div>';
    }
  }

  function renderTabs(keys) {
    const tabs = $('tabs');
    tabs.innerHTML = keys.map(function (k, i) {
      return '<button class="tab' + (i === 0 ? ' active' : '') +
             '" data-k="' + esc(k) + '">' + esc(k) + '</button>';
    }).join('');
    tabs.querySelectorAll('.tab').forEach(function (t) {
      t.onclick = function () {
        tabs.querySelectorAll('.tab').forEach(function (x) {
          x.classList.remove('active');
        });
        t.classList.add('active');
        renderForm(t.dataset.k);
      };
    });
  }

  /* 参数表单由后端 schema 自动生成。
   *
   * ★ 这是 base.py 里 Param(label/help/unit/options) 的直接消费者。
   *   加一个新参数只要在能力单元的 schema() 里写一行，界面自动出现 ——
   *   不用改前端。这是「契约驱动 UI」的实际收益。 */
  function renderForm(key) {
    const body = $('settingsBody');
    const params = schemaCache[key];
    if (!Array.isArray(params)) {
      body.innerHTML = '<div class="muted">该单元无参数定义</div>';
      return;
    }
    body.innerHTML = params.map(function (p) {
      const label = p.label || p.key;
      const unit = p.unit ? '<span class="field-unit">' + esc(p.unit) + '</span>' : '';
      let input;
      if (p.type === 'enum') {
        input = '<select data-k="' + esc(p.key) + '">' +
          (p.options || []).map(function (o) {
            return '<option value="' + esc(o) + '"' +
                   (o === p.default ? ' selected' : '') + '>' + esc(o) + '</option>';
          }).join('') + '</select>';
      } else if (p.type === 'bool') {
        input = '<select data-k="' + esc(p.key) + '">' +
          '<option value="true"' + (p.default === true ? ' selected' : '') + '>开启</option>' +
          '<option value="false"' + (p.default === false ? ' selected' : '') + '>关闭</option>' +
          '</select>';
      } else {
        const t = p.type === 'number' ? 'number' : 'text';
        const min = p.min !== undefined ? ' min="' + p.min + '"' : '';
        const max = p.max !== undefined ? ' max="' + p.max + '"' : '';
        const step = p.step !== undefined ? ' step="' + p.step + '"' : '';
        const val = p.default !== undefined && p.default !== null ? p.default : '';
        input = '<input type="' + t + '" data-k="' + esc(p.key) + '"' +
                ' value="' + esc(String(val)) + '"' + min + max + step + '>';
      }
      return '<div class="field">' +
        '<div class="field-label">' + esc(label) +
          '<span class="field-key">' + esc(p.key) + '</span></div>' +
        (p.help ? '<div class="field-help">' + esc(p.help) + '</div>' : '') +
        input + unit +
        '</div>';
    }).join('');
  }

  $('btnReload').onclick = async function () {
    try {
      const r = await post('/api/reload');
      $('settingsHint').textContent = r.ok
        ? '已重载流程（第 ' + r.reload_count + ' 次）'
        : '重载失败：' + r.error;
    } catch (e) {
      $('settingsHint').textContent = '重载失败：' + e.message;
    }
  };

  // ══ 弹层关闭 ══
  document.querySelectorAll('[data-close]').forEach(function (el) {
    el.onclick = function () { closeModal(el.dataset.close); };
  });
  document.querySelectorAll('.modal').forEach(function (m) {
    m.onclick = function (e) {
      if (e.target === m) closeModal(m.id);
    };
  });
  function closeModal(id) { $(id).hidden = true; }

  // ══ 页签切换 ══
  let curPage = 'prod';
  let curHours = 8;

  document.querySelectorAll('.tab-top').forEach(function (btn) {
    btn.onclick = function () {
      document.querySelectorAll('.tab-top').forEach(function (b) {
        b.classList.remove('active');
      });
      btn.classList.add('active');
      curPage = btn.dataset.page;
      $('pageProd').hidden = curPage !== 'prod';
      $('pageStats').hidden = curPage !== 'stats';
      if (curPage === 'stats') {
        loadRecipes().then(function () {
          loadDates().then(function () { loadStats(); });
        });
      }
    };
  });

  // ══ 统计页 ══
  document.querySelectorAll('#segRange button').forEach(function (b) {
    b.onclick = function () {
      document.querySelectorAll('#segRange button').forEach(function (x) {
        x.classList.remove('active');
      });
      b.classList.add('active');
      curHours = parseInt(b.dataset.h, 10);
      loadStats();
    };
  });

  // ══ 漂移告警 ══
  function setDriftPanel(open) {
    $('driftPanel').hidden = !open;
    $('driftScrim').hidden = !open;
    if (open) {
      // ★ 打开就一定渲染，不等 pollDrift 回来再说。
      //   之前的写法只在 pollDrift 成功后才用 driftCache 渲染，
      //   而徽标隐藏（无告警）时用户根本点不到，等于
      //   "没告警就看不了基线状态和预测" —— 恰恰是最该确认"一切正常"的时候。
      if (driftCache) renderDriftPanel(driftCache);
      pollDrift();
    }
  }
  $('driftBadge').onclick = function () {
    setDriftPanel($('driftPanel').hidden);
  };
  $('dpClose').onclick = function () { setDriftPanel(false); };
  $('driftScrim').onclick = function () { setDriftPanel(false); };
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && !$('driftPanel').hidden) setDriftPanel(false);
  });
  $('dpCheck').onclick = async function () {
    this.disabled = true;
    this.textContent = '检查中…';
    try {
      await api('/api/drift/check?force=1');
      await pollDrift();
    } catch (_) { /* 忽略 */ }
    this.textContent = '现在查一次';
    this.disabled = false;
  };

  // ══ 基线 ══
  $('blRecipe').onchange = function () {
    // 换配方就要重新读那个配方的基线 —— 各产品互不影响
    try { localStorage.setItem('codeqc.blRecipe', curBlRecipe()); } catch (_) {}
    detailBaseline = null;
    loadBaselineBox();
    // ★ 同时告诉后端"人选定的是这个配方"，让漂移监控固定住，
    //   不要被"最近一条数据"切回自动值 ——
    //   否则人正在看 A 产品的告警，一扫数据就跳到 B 了，什么也看不成。
    post('/api/drift/recipe', { recipe: curBlRecipe() })
      .then(pollDrift)
      .catch(function () { /* 失败不挡主流程 */ });
  };
  $('btnBlPreview').onclick = openBaselinePreview;
  $('btnBlBuild').onclick = doBuildBaseline;
  $('blConfirm').onchange = function () {
    // 没勾确认就不给点 —— 覆盖基线是会影响判定的操作，不能被顺手点掉
    const ok = this.checked;
    $('btnBlBuild').disabled = !ok || !$('btnBlBuild').dataset.ready;
  };

  // ══ 历史筛选与翻页 ══
  ['histDate', 'histShift', 'histOnly'].forEach(function (id) {
    const el = $(id);
    if (el) el.onchange = function () { loadHistory(true); };
  });
  $('btnHistRefresh').onclick = function () {
    loadDates().then(function () { loadHistory(true); });
  };
  $('histPrev').onclick = function () {
    if (histPage > 0) { histPage--; loadHistory(false); }
  };
  $('histNext').onclick = function () {
    if ((histPage + 1) * HIST_SIZE < histTotal) { histPage++; loadHistory(false); }
  };

  // ══ 判定详情：两个入口都要有 ══
  // ① 统计页明细表点行（工程师/班组长查历史）
  document.addEventListener('click', function (e) {
    const tr = e.target.closest ? e.target.closest('#tblBody tr.row-clickable') : null;
    if (tr) {
      const idx = parseInt(tr.dataset.idx, 10);
      const row = detailRows[idx];
      if (row) loadBaseline().then(function (b) { showDetail(row, b); });
      return;
    }
    // ② 生产页事件流点条目（操作工看到 NG 当场点开）
    const ev = e.target.closest ? e.target.closest('#events .ev-clickable') : null;
    if (ev && ev.dataset.ts) openDetailByTs(ev.dataset.ts);
  });

  async function loadStats() {
    try {
      // ★ KPI 要跟着时间范围走。原来这里没带 hours，
      //   切 24h/3天/7天 时 KPI 卡片纹丝不动，看起来像"只有当下的数据"。
      const sum = await api('/api/summary?hours=' + curHours);
      if (!sum.available) {
        $('kTotal').textContent = '—';
        $('chartHint').textContent = sum.hint || '统计数据不可用';
        $('reasonList').innerHTML =
          '<div class="muted">' + esc(sum.hint || '流程里没有 record 节点') + '</div>';
        return;
      }
      $('kTotal').textContent = fmtNum(sum.total);
      $('kOk').textContent = fmtNum(sum.ok);
      $('kNg').textContent = fmtNum(sum.ng);
      $('kRate').textContent = sum.total
        ? ((1 - sum.ng_rate) * 100).toFixed(2) + '%' : '—';
      $('kAvg').textContent = sum.avg_ms ? Math.round(sum.avg_ms) + ' ms' : '—';

      // 原因分布
      const reasons = sum.ng_reasons || {};
      const keys = Object.keys(reasons).sort(function (a, b) {
        return reasons[b] - reasons[a];
      });
      if (!keys.length) {
        $('reasonList').innerHTML = '<div class="muted">没有不合格品</div>';
      } else {
        const maxN = reasons[keys[0]] || 1;
        $('reasonList').innerHTML = keys.map(function (k) {
          const pct = (reasons[k] / maxN * 100).toFixed(1);
          return '<div class="reason-row">' +
            '<span class="reason-name" title="' + esc(k) + '">' + esc(k) + '</span>' +
            '<span class="reason-bar-bg"><span class="reason-bar" style="width:' +
              pct + '%"></span></span>' +
            '<span class="reason-num">' + reasons[k] + '</span></div>';
        }).join('');
      }

      // 分小时趋势
      const h = await api('/api/hourly?hours=' + curHours);
      renderChart(h.hours || []);

      // 指标态势 + 历史（并行拉，省一轮等待）
      await Promise.all([loadMetrics(), loadHistory(true)]);
    } catch (e) {
      $('chartHint').textContent = '加载失败：' + e.message;
    }
  }

  /* ══════════════════════════════════════════════════════════
     指标态势
     ──────────────────────────────────────────────────────────
     为什么不能只摆 8 个数字：
       "对比度 0.75" 本身没有意义 —— 操作工不知道 0.75 是好是坏。
     每个指标必须带三样东西才能被读懂：
       ① 当前均值
       ② 参照（基线 p50，没有基线就显示空，绝不编）
       ③ 方向（比基线差还是好，差多少）

     ★ 设备项（照明水平）单独标出来并压暗 ——
       它不是判 NG 的理由，混在质量项里会误导人。
     ══════════════════════════════════════════════════════════ */

  // METRIC_NAMES / EQUIPMENT_METRICS 见上方详情页定义

  async function loadMetrics() {
    const grid = $('metricGrid');
    const empty = $('metricEmpty');
    if (!grid) return;
    try {
      // 最近 1 小时的"当前值"+ 本次区间的走势
      const [latest, trend, base] = await Promise.all([
        api('/api/metrics-latest?hours=1'),
        api('/api/metrics-trend?hours=' + curHours),
        loadBaseline()
      ]);
      // 基线框跟指标同时刷新 —— 两者是一体的（没有基线，指标读不懂）
      loadBaselineBox();

      const hasData = latest && latest.available && latest._n > 0;
      if (!hasData) {
        grid.innerHTML = '';
        empty.hidden = false;
        empty.innerHTML = '这段时间没有指标数据。<br>' +
          '<span class="muted">可能是升级前的旧记录（那时还没存指标），' +
          '或质量模块未启用。</span>';
        $('metricTrend').innerHTML = '';
        $('metricRangeHint').textContent = '';
        $('metricTrendHint').textContent = '';
        return;
      }
      empty.hidden = true;

      $('metricRangeHint').textContent = '近 1 小时 ' + latest._n + ' 件';

      // 维度顺序：先质量项（按后端给的顺序），设备项沉底
      const dims = (trend.dimensions && trend.dimensions.length
        ? trend.dimensions
        : Object.keys(latest).filter(function (k) { return k[0] !== '_'; }))
        .filter(function (k) { return typeof latest[k] === 'number'; });

      dims.sort(function (a, b) {
        const ea = EQUIPMENT_METRICS[a] ? 1 : 0;
        const eb = EQUIPMENT_METRICS[b] ? 1 : 0;
        return ea - eb;
      });

      grid.innerHTML = dims.map(function (k) {
        const v = latest[k];
        const equip = EQUIPMENT_METRICS[k];
        const name = METRIC_NAMES[k] || k;

        // 与基线比
        let delta = null, cls = '';
        const b = (base && base.items && base.items[k]) ? base.items[k] : null;
        if (b && typeof b.p50 === 'number' && Math.abs(b.p50) > 1e-9) {
          delta = (v - b.p50) / Math.abs(b.p50);
          const tol = DRIFT_TOL[k] || 0.20;
          const ad = Math.abs(delta);
          cls = ad > tol * 2 ? 'bad' : ad > tol ? 'warn' : 'good';
        } else {
          // ★ 没有基线时不能给任何颜色（含 good）。
          //   实测踩到：无基线的 3 项显示成绿色，
          //   看的人会以为"这三项合格"，其实是我们根本不知道它合不合格。
          //   给一个中性样式，并让下面的"无基线可比"字样说清楚。
          cls = 'nobase';
        }

        // 迷你走势：把该维度在各小时的均值画成小柱
        const pts = (trend.series || [])
          .map(function (x) { return x.metrics && x.metrics[k]; })
          .filter(function (x) { return typeof x === 'number'; });
        const spark = sparkline(pts, cls);

        return '<div class="metric-cell' + (equip ? ' equip' : '') + '">' +
          '<div class="mc-name">' + esc(name) +
            (equip ? '<span class="equip-tag">设备</span>' : '') + '</div>' +
          '<div class="mc-value ' + cls + '">' + v.toFixed(3) + '</div>' +
          '<div class="mc-delta">' +
            (delta === null
              ? '<span class="muted">无基线可比</span>'
              : (delta >= 0 ? '▲ +' : '▼ ') + (delta * 100).toFixed(1) + '%') +
          '</div>' +
          spark +
          '</div>';
      }).join('');

      // ★ 走势窗口要说清楚，并且跟上面的时间范围联动。
      //   实测踩到：默认本班 8 小时只有 9 个点，光源老化（-1%/时）
      //   在 8 小时里只掉 0.7%，看上去"很稳"，实际已经在坏了。
      //   用户不知道走势只覆盖 8 小时，就会误判"没问题"。
      const n = (trend.series || []).length;
      const winTxt = curHours >= 24
        ? (curHours / 24) + ' 天'
        : curHours + ' 小时';
      $('metricTrendHint').textContent = n
        ? '最近 ' + winTxt + '，' + n + ' 个小时点'
        : '还没有足够的历史点';
      // 窗口太短时提示一句，避免"看着很稳"的错觉
      if (curHours < 72 && n > 2) {
        $('metricTrendHint').innerHTML +=
          ' <span class="mt-hint-warn">· 慢速老化需要看 3 天以上</span>';
      }
      /* ★ 走势行不能机械取前 6 个。
         实测：照明水平明明是唯一在动的指标，却因为排第 7 被切掉，
         剩下的 6 条全是"水平直线"——恰好把最该看的信息藏了。
         改成：按"变化幅度"排序，动的排前面；不动的压到最后并标出来。 */
      const withPts = dims.map(function (k) {
        const pts = (trend.series || []).map(function (x) {
          return { h: x.hour, v: (x.metrics && x.metrics[k]) };
        }).filter(function (x) { return typeof x.v === 'number'; });
        if (pts.length < 2) return null;
        const vs = pts.map(function (x) { return x.v; });
        const lo = Math.min.apply(null, vs);
        const hi = Math.max.apply(null, vs);
        // 相对变化幅度：用极差 / 均值，避免不同量纲不可比
        const mid = (lo + hi) / 2 || 1;
        return { k: k, pts: pts, lo: lo, hi: hi, span: Math.abs(hi - lo) / Math.abs(mid) };
      }).filter(Boolean);

      withPts.sort(function (a, b) { return b.span - a.span; });

      const shown = withPts.filter(function (x) { return x.span > 0.005; });
      const flat = withPts.filter(function (x) { return x.span <= 0.005; });

      const rows = shown.map(function (x) {
        const k = x.k;
        const vals = x.pts.map(function (y) { return y.v; });
        // 用更多像素高度，小变化才看得出来
        return '<div class="mt-row">' +
          '<span class="mt-label">' + esc(METRIC_NAMES[k] || k) + '</span>' +
          sparkline(vals, '', 160, 26) +
          // ★ 用「起点 → 终点」，不是「最小 → 最大」。
          //   写 min→max 会把"210 降到 191"显示成"191 → 210"，
          //   方向完全反了 —— 看的人会以为是上升。
          '<span class="mt-range mono">' +
          vals[0].toFixed(2) + ' → ' + vals[vals.length - 1].toFixed(2) +
          ' <span class="mt-delta">' +
          pctText((vals[vals.length - 1] - vals[0]) / (vals[0] || 1)) +
          '</span></span></div>';
      }).join('');

      const flatNote = flat.length
        ? '<div class="mt-flat">另有 ' + flat.length + ' 项在这段时间里基本没变：' +
          flat.map(function (x) { return esc(METRIC_NAMES[x.k] || x.k); }).join('、') +
          '</div>'
        : '';

      $('metricTrend').innerHTML = rows
        ? rows + flatNote
        : '<div class="muted">还没有足够的历史点画走势</div>';
    } catch (e) {
      grid.innerHTML = '';
      empty.hidden = false;
      empty.textContent = '指标加载失败：' + e.message;
    }
  }

  /* ══════════════════════════════════════════════════════════
     漂移告警
     ──────────────────────────────────────────────────────────
     为什么放顶栏而不是统计页：
       看生产页的人（操作工）最需要知道"现在这台的指标在往下走"，
       但他在盯产量，不会主动翻统计页。所以徽标要常驻。

     ★ 徽标只在有告警时出现。没告警时占位是噪音，
       久了人就不看了 —— 告警系统最常见的退化就是"永远亮着"。
     ══════════════════════════════════════════════════════════ */
  let driftCache = null;

  async function pollDrift() {
    try {
      const d = await api('/api/drift');
      driftCache = d;
      renderDriftBadge(d);
      if (!$('driftPanel').hidden) renderDriftPanel(d);
    } catch (_) { /* 网络抖动不弹任何东西，避免干扰产线 */ }
  }

  function renderDriftBadge(d) {
    const el = $('driftBadge');
    // ★ 不能"没告警就彻底隐藏"。
    //   隐藏之后用户点不到抽屉 —— 而"确认一切正常"恰恰是最常见的使用场景
    //   （尤其是想知道"还有多久要换光源"的时候）。
    //   改成：无告警显示中性「指标正常」，有告警才变橙/红。
    el.hidden = false;
    el.classList.toggle('crit', d.critical_count > 0);
    el.classList.toggle('warn', d.active_count > 0 && !d.critical_count);
    el.classList.toggle('idle', !d.active_count);

    let t;
    if (d.active_count) {
      // ★ 文案必须区分"总共有几条"和"其中几条严重"。
      //   第一版写成 count + ' 严重'，2 条里只有 1 条严重却显示"2 严重"，
      //   会让人误判紧急程度。
      t = d.active_count + ' 项漂移';
      if (d.critical_count > 0) t += '（' + d.critical_count + ' 严重）';
    } else if (d.forecast && d.forecast.length) {
      t = '指标正常 · 1 项待关注';
    } else {
      t = '指标正常';
    }
    $('driftBadgeText').textContent = t;
  }

  function renderDriftPanel(d) {
    const body = $('dpBody');
    // ★ 必须显示当前配方：多产品现场，看告警的人第一句就会问
    //   "这是哪个产品在报警"。不写等于没法判断该不该处理。
    const rcLabel = d.recipe ? '配方「' + d.recipe + '」· ' : '';
    $('dpSub').textContent = d.has_baseline
      ? rcLabel + d.baseline_at + ' · ' + d.baseline_samples + ' 件'
      : rcLabel + '还没建基线';

    if (!d.has_baseline) {
      body.innerHTML =
        '<div class="dp-empty">' +
        (d.recipe
          ? '配方「' + esc(d.recipe) + '」还没有基线，所以不做漂移判断。<br>'
          : '没有基线，所以不做漂移判断 —— 没有参照物就没法说"漂了"。<br>') +
        '<span class="muted">到「统计 → 指标态势 → 基线」给这个配方建一个。</span></div>';
      return;
    }

    const act = d.active || [];
    const fc = d.forecast || [];

    // ★ 预测和告警必须分开放、分开说。
    //   混在一起会让人以为"已经在报警了"，然后去处理一个还没发生的事；
    //   而真正的告警反而被淹在下面。
    let fcHtml = '';
    if (fc.length) {
      fcHtml = '<div class="dp-fc-head">提前预警 · 还没超标，但照这个走势会超</div>' +
        fc.slice(0, 4).map(function (f) {
          const name = METRIC_NAMES[f.key] || f.key;
          const cur = (f.drift * 100).toFixed(1);
          // ★ 永远给区间，不给单点。单点会被当成承诺
          let span;
          if (f.days_low >= 1) {
            span = '约 ' + f.days_low.toFixed(1) + '~' + f.days_high.toFixed(1) + ' 天';
          } else {
            span = '约 ' + Math.max(1, Math.round(f.hours_low)) + '~' +
                   Math.round(f.hours_high) + ' 小时';
          }
          const conf = f.confidence === 'high' ? '较可信'
            : f.confidence === 'medium' ? '中等' : '粗略';
          return '<div class="dp-fc">' +
            '<div class="dp-fc-title">' + esc(name) +
              ' <span class="dp-fc-drift">当前 ' + cur + '%</span></div>' +
            '<div class="dp-fc-time">' + span + ' 后到容差边界 ' +
              '<span class="dp-fc-conf">' + conf + '</span></div>' +
            '<div class="dp-fc-note">按最近 72 小时的走势外推，只是估计，不是预测。</div>' +
            '</div>';
        }).join('');
    }

    if (!act.length) {
      const checked = d.last_check
        ? '上次检查：' + fmtAgo(d.last_check) + '，一切正常'
        : '还没到该检查的时候（攒够 ' + (d.min_samples || 20) + ' 件才判一次）';
      body.innerHTML = '<div class="dp-empty dp-ok">' + esc(checked) + '</div>' + fcHtml;
      renderSenderStatus(d);
      return;
    }

    body.innerHTML = act.map(function (a) {
      const crit = a.severity === 'critical';
      const dur = a.duration_sec
        ? Math.round(a.duration_sec / 60) + ' 分钟'
        : '刚开始';
      return '<div class="dp-item ' + (crit ? 'crit' : 'warn') + '">' +
        '<div class="dp-item-head">' +
          '<span class="dp-sev">' + (crit ? '严重' : '注意') + '</span>' +
          '<span class="dp-item-title">' + esc(a.title) + '</span>' +
          '<span class="dp-item-meta">持续 ' + dur +
            (a.count > 1 ? ' · ' + a.count + ' 次' : '') + '</span>' +
        '</div>' +
        (a.detail ? '<div class="dp-item-detail">' + esc(a.detail) + '</div>' : '') +
        (a.hint ? '<div class="dp-item-hint">先查：' + esc(a.hint) + '</div>' : '') +
        '<div class="dp-item-foot">' +
          '<button class="btn btn-ghost btn-sm" data-ack="' + esc(a.key) + '">我看到了</button>' +
        '</div>' +
        '</div>';
    }).join('') + fcHtml;

    // 绑定"我看到了"
    body.querySelectorAll('[data-ack]').forEach(function (btn) {
      btn.onclick = async function () {
        const key = btn.dataset.ack;
        btn.disabled = true;
        try {
          await post('/api/drift/ack', { key: key });
          btn.textContent = '已记录';
          pollDrift();
        } catch (e) {
          btn.textContent = '失败';
        }
      };
    });
  }

  /* 发送状态。放在抽屉底部，一行说清楚。
     ★ 必须显示"发出去没有"：
       配了 webhook 但一直失败，界面上一切正常，
       人以为告警会有人收到，其实没人收到 —— 这比没有告警更危险。 */
  function renderSenderStatus(d) {
    const el = $('dpFoot');
    if (!el) return;
    const st = d.sender || {};
    const chans = [];
    if (st.log) chans.push('本地日志');
    if (st.webhook) chans.push('Webhook');
    if (st.email) chans.push('邮件');
    if (!chans.length) chans.push('仅屏幕');

    let status, cls;
    if (st.failed > 0 && !st.sent) {
      status = '发不出去'; cls = 'bad';
    } else if (st.failed > 0) {
      status = '部分失败'; cls = 'warn';
    } else if (st.pending > 0) {
      status = '待发 ' + st.pending; cls = '';
    } else {
      status = '已发 ' + (st.sent || 0); cls = 'ok';
    }
    el.innerHTML =
      '<span class="dp-send ' + cls + '">' + esc(status) + '</span>' +
      '<span class="muted">· ' + esc(chans.join(' / ')) + '</span>' +
      (st.dropped ? '<span class="dp-send warn">· 丢弃 ' + st.dropped + '</span>' : '') +
      (st.last_error
        ? '<span class="dp-send bad" title="' + esc(st.last_error) + '">· 最近一次失败</span>'
        : '') +
      '<div class="spacer"></div>' +
      '<button class="btn btn-ghost btn-sm" id="btnAlertTest">通道自检</button>';

    const btn = $('btnAlertTest');
    if (btn) {
      btn.onclick = async function () {
        btn.disabled = true;
        btn.textContent = '发送中…';
        try {
          const r = await post('/api/alerts/test', {});
          const c = r.channels || {};
          const parts = Object.keys(c).map(function (k) {
            return k + (c[k] ? ' ✓' : ' ✗');
          });
          el.insertAdjacentHTML('afterbegin',
            '<span class="dp-send ' + (r.ok ? 'ok' : 'bad') + '">' +
            esc(parts.join('  ')) + '</span>');
        } catch (e) {
          el.insertAdjacentHTML('afterbegin',
            '<span class="dp-send bad">自检失败：' + esc(e.message) + '</span>');
        }
        btn.textContent = '通道自检';
        btn.disabled = false;
      };
    }
  }

  /* 百分比文本。★ toFixed(1) 对 -0.04 会给出 "-0.0"，
     再拼个 "+" 就成 "+-1.1%" —— 实测出现过。统一在这里处理。 */
  function pctText(ratio) {
    const v = ratio * 100;
    if (Math.abs(v) < 0.05) return '持平';
    return (v > 0 ? '+' : '') + v.toFixed(1) + '%';
  }

  /* 从 "YYYY-MM-DD HH:MM:SS" 或时间戳里取出时分秒。 */
  function fmtClock(ts) {
    if (!ts) return '--:--';
    const s = String(ts);
    const m = s.match(/(\d{2}:\d{2}:\d{2})$/);
    if (m) return m[1];
    // 纯数字（unix 秒/毫秒）
    const n = Number(s);
    if (!isNaN(n) && n > 0) {
      const d = new Date(n > 1e12 ? n : n * 1000);
      if (!isNaN(d.getTime())) {
        return String(d.getHours()).padStart(2,'0') + ':' +
               String(d.getMinutes()).padStart(2,'0') + ':' +
               String(d.getSeconds()).padStart(2,'0');
      }
    }
    return s.slice(-8);
  }

  function fmtAgo(ts) {
    const s = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    if (s < 60) return s + ' 秒前';
    if (s < 3600) return Math.floor(s / 60) + ' 分钟前';
    return Math.floor(s / 3600) + ' 小时前';
  }

  /* ══════════════════════════════════════════════════════════
     基线
     ──────────────────────────────────────────────────────────
     没有基线，指标就只是一个数字 —— 判断不了"今天比昨天差"。
     所以这里做"一键建基线"：拿最近的良品定标。

     ★ 三个必须说清楚的事（都由界面负责讲，不指望用户自己想）：
       1. 只用良品。混进不良品会把基线拉低，之后**真出问题报不出来**。
       2. 会覆盖旧基线，且留备份。
       3. 哪些指标样本不足、被跳过 —— 明说，不假装全建好了。
     ══════════════════════════════════════════════════════════ */

  /* 当前选中的配方。
     ★ 空字符串表示"未命名配方"（老部署没有配方概念，沿用 baseline.json）。 */
  function curBlRecipe() {
    return $('blRecipe') ? $('blRecipe').value : '';
  }

  /* 填充配方下拉框。 */
  async function loadRecipes() {
    try {
      const d = await api('/api/recipes');
      const sel = $('blRecipe');
      const keep = sel.value;
      const list = d.recipes || [];
      sel.innerHTML = list.length
        ? list.map(function (x) {
            const name = x.recipe === '(未命名)' ? '' : x.recipe;
            const label = x.recipe + '（' + x.good + ' 良品 / ' + x.total + ' 件）';
            return '<option value="' + esc(name) + '">' + esc(label) + '</option>';
          }).join('')
        : '<option value="">（暂无记录）</option>';
      // ★ 保持用户的选择；否则用**上次记住的**；再否则才用当前生产的配方。
      //   为什么要有 localStorage：操作工选定看 B 产品，刷新一下跳回 A，
      //   等于没得选。这个选择必须比他这次会话活得久。
      let saved = '';
      try { saved = localStorage.getItem('codeqc.blRecipe') || ''; } catch (_) {}
      const want = keep || saved || d.current || '';
      const has = Array.from(sel.options).some(function (o) { return o.value === want; });
      sel.value = has ? want : (sel.options[0] ? sel.options[0].value : '');
    } catch (_) { /* 配方列表失败不挡主流程 */ }
  }

  async function loadBaselineBox() {
    const st = $('blStatus');
    const body = $('blBody');
    if (!st) return;
    try {
      const rc = curBlRecipe();
      const b = await api('/api/baseline?recipe=' + encodeURIComponent(rc));
      if (!b.found) {
        st.textContent = '这个配方还没建过';
        body.innerHTML =
          '<div class="bl-none">' +
          '没建基线时，指标只能看"是多少"，判断不了"变好还是变差"。<br>' +
          '<span class="muted">建议先用一段时间良品，再点「看看能建什么」。' +
          '不同产品要各建各的 —— 用一个产品的基线判另一个，会全线误报。</span>' +
          '</div>';
        return;
      }
      st.textContent = b.built_at + ' · ' + b.sample_count + ' 件';
      const items = b.items || {};
      const keys = Object.keys(items);
      const noBase = Object.keys(METRIC_NAMES).filter(function (k) {
        return items[k] === undefined && !EQUIPMENT_METRICS[k];
      });
      body.innerHTML =
        '<div class="bl-items">' +
        keys.map(function (k) {
          const it = items[k];
          return '<span class="bl-chip" title="p50 中位数">' +
            esc(METRIC_NAMES[k] || k) + ' <b>' + it.p50.toFixed(3) + '</b></span>';
        }).join('') +
        '</div>' +
        (noBase.length
          ? '<div class="bl-missing">这几项没进基线：' +
            noBase.map(function (k) { return esc(METRIC_NAMES[k] || k); }).join('、') +
            ' <span class="muted">（良品样本不足 5 个，或从未测到该维度）</span></div>'
          : '');
    } catch (e) {
      st.textContent = '读取失败';
      body.innerHTML = '<span class="muted">' + esc(e.message) + '</span>';
    }
  }

  async function openBaselinePreview() {
    const box = $('blPreviewBody');
    $('blResult').hidden = true;
    $('blConfirm').checked = false;
    $('btnBlBuild').disabled = true;
    $('modalBaseline').hidden = false;
    box.innerHTML = '统计中…';
    try {
      const rc = curBlRecipe();
      $('blTarget').innerHTML = '将要建立的基线属于：<b>' +
        esc(rc || '未命名配方') + '</b>';
      const d = await api('/api/baseline/preview?limit=500&recipe=' + encodeURIComponent(rc));
      if (!d.available) {
        box.innerHTML = '<span class="muted">' + esc(d.note || '不可用') + '</span>';
        return;
      }
      const dims = d.dims || {};
      const ks = Object.keys(dims);
      if (!ks.length) {
        box.innerHTML =
          '<div class="bl-warn-inline">' +
          '最近的良品里<b>没有指标数据</b>。<br>' +
          '<span class="muted">可能是升级前的旧记录（那时还没存指标），' +
          '或质量模块未启用。先跑一段新生产再来。</span></div>';
        return;
      }
      const enough = ks.filter(function (k) { return dims[k].enough; });
      const few = ks.filter(function (k) { return !dims[k].enough; });

      box.innerHTML =
        '<div class="bl-summary">' +
          '将用 <b>' + d.samples + '</b> 件良品建立基线' +
          (d.can_build ? '' : ' <span class="tag-ng">样本不足 5 件，建不出基线</span>') +
        '</div>' +
        '<div class="bl-items">' +
        ks.map(function (k) {
          const x = dims[k];
          return '<span class="bl-chip' + (x.enough ? '' : ' weak') + '">' +
            esc(METRIC_NAMES[k] || k) + ' <b>' + x.n + '</b> 件' +
            (x.enough ? '' : ' <span class="tag-ng">不足</span>') +
            '</span>';
        }).join('') +
        '</div>' +
        (few.length
          ? '<div class="bl-missing">这 ' + few.length + ' 项样本不足 5 件，' +
            '会被跳过（分位数算不准，给了反而误导）：' +
            few.map(function (k) { return esc(METRIC_NAMES[k] || k); }).join('、') +
            '</div>'
          : '');

      // 能建 = 样本够；但要用户勾了确认才真的能点（见 blConfirm.onchange）
      const btn = $('btnBlBuild');
      btn.dataset.ready = d.can_build ? '1' : '';
      btn.disabled = !(d.can_build && $('blConfirm').checked);
    } catch (e) {
      box.innerHTML = '<span class="muted">加载失败：' + esc(e.message) + '</span>';
    }
  }

  async function doBuildBaseline() {
    const btn = $('btnBlBuild');
    const res = $('blResult');
    btn.disabled = true;
    btn.textContent = '建立中…';
    try {
      const r = await post('/api/baseline/build',
        { limit: 500, confirm: true, recipe: curBlRecipe() });
      res.hidden = false;
      if (!r.ok) {
        res.className = 'hint warn';
        res.textContent = '没建成：' + (r.note || '未知原因');
        return;
      }
      res.className = 'hint ok';
      res.innerHTML = '<b>建好了。</b>' + esc(r.note || '') +
        (r.overwritten ? '<br><span class="muted">已覆盖旧基线，' +
          (r.backup ? '备份：' + esc(r.backup) : '未留备份') + '</span>' : '') +
        (r.skipped && r.skipped.length
          ? '<br><span class="muted">跳过：' + esc(r.skipped.join('、')) + '</span>'
          : '');
      $('blConfirm').checked = false;
      // ★ 必须清缓存：loadBaseline() 有一次性缓存，
      //   不清的话建完基线，指标格还显示"无基线可比"（实测踩到）。
      detailBaseline = null;
      await loadRecipes();
      await loadBaselineBox();
      await loadMetrics();
    } catch (e) {
      res.hidden = false;
      res.className = 'hint warn';
      res.textContent = '建立失败：' + e.message;
    } finally {
      btn.textContent = '建立基线';
      btn.disabled = true;
    }
  }

  /* 迷你折线（内联 SVG，不引图表库）。
     w/h 可按需给，默认给指标卡里用的小尺寸。 */
  function sparkline(vals, cls, w, h) {
    w = w || 60; h = h || 18;
    if (!vals || vals.length < 2) {
      return '<svg class="spark" width="' + w + '" height="' + h + '"></svg>';
    }
    const min = Math.min.apply(null, vals);
    const max = Math.max.apply(null, vals);
    const span = (max - min) || 1;
    const stepX = w / (vals.length - 1);
    const pad = 2;
    let d = '';
    vals.forEach(function (v, i) {
      const x = i * stepX;
      const y = h - pad - ((v - min) / span) * (h - pad * 2);
      d += (i === 0 ? 'M' : 'L') + x.toFixed(1) + ' ' + y.toFixed(1);
    });
    return '<svg class="spark ' + (cls || '') + '" width="' + w +
      '" height="' + h + '" viewBox="0 0 ' + w + ' ' + h + '" aria-hidden="true">' +
      '<path d="' + d + '" fill="none" stroke="currentColor" stroke-width="1.4" ' +
      'stroke-linecap="round" stroke-linejoin="round"/></svg>';
  }

  /* ══════════════════════════════════════════════════════════
     检查历史
     ──────────────────────────────────────────────────────────
     原来"明细记录"只有最近 200 条、不能按天翻、不能翻页 ——
     现场要看"昨天下午那批出了什么问题"根本查不到。

     现在：日期 + 班次 + 结果 三个筛选，分页翻，点行看详情。
     ══════════════════════════════════════════════════════════ */
  let histPage = 0;
  const HIST_SIZE = 50;
  let histTotal = 0;

  async function loadHistory(reset) {
    if (reset) histPage = 0;
    const date = $('histDate').value;
    const shift = $('histShift').value;
    const only = $('histOnly').value;

    try {
      const d = await api('/api/history?limit=' + HIST_SIZE +
        '&offset=' + (histPage * HIST_SIZE) +
        '&date=' + encodeURIComponent(date) +
        '&shift=' + encodeURIComponent(shift) +
        '&only=' + encodeURIComponent(only));

      histTotal = d.total || 0;
      detailRows = d.rows || [];
      const body = $('histBody');

      if (!detailRows.length) {
        body.innerHTML = '<tr><td colspan="7" class="muted">' +
          (d.error ? esc(d.error) : '没有符合条件的记录') + '</td></tr>';
        $('histPager').hidden = true;
        $('histCountHint').textContent = '';
        return;
      }

      body.innerHTML = detailRows.map(function (r, i) {
        // 指标摘要：只报数量和最差的那一项，展开看详情
        // ★ 不要用 indexOf('_grade')<0 —— barcode_grade 是指标名，
        //   会被误排除（实测踩过）。只排除已知指标的 "<key>_grade"。
        const ms = r.metrics || {};
        const nk = Object.keys(ms).filter(function (k) { return !isGradeKey(k); });
        let msum = '<span class="muted">—</span>';
        if (nk.length) {
          msum = nk.length + ' 项';
          const bad = r.ng_fields && r.ng_fields.length;
          if (bad) msum += ' <span class="tag-ng">' + bad + ' 项不过</span>';
        }
        return '<tr class="row-clickable" data-idx="' + i + '">' +
          // 有日期筛选时只显示时分秒（年份冗余）；没筛时显示月日时分，
          // 跨年数据要看得出年份，所以保留到年
          '<td class="mono">' + esc(date
              ? (r.ts || '').slice(11)
              : (r.ts || '').slice(2, 19)) + '</td>' +
          '<td>' + esc(r.shift || '') + '</td>' +
          '<td class="' + (r.ok ? 'tag-ok' : 'tag-ng') + '">' +
            (r.ok ? 'OK' : 'NG') + '</td>' +
          '<td>' + esc(r.reason || '') + '</td>' +
          '<td class="mono">' + (r.ms || 0) + 'ms</td>' +
          '<td class="mono">' + esc(r.text || '') + '</td>' +
          '<td class="mono">' + msum + '</td>' +
          '</tr>';
      }).join('');

      // 分页
      const pages = Math.max(1, Math.ceil(histTotal / HIST_SIZE));
      $('histPager').hidden = pages <= 1;
      $('histPageInfo').textContent =
        '第 ' + (histPage + 1) + ' / ' + pages + ' 页 · 共 ' + histTotal + ' 条';
      $('histPrev').disabled = histPage <= 0;
      $('histNext').disabled = histPage >= pages - 1;
      $('histCountHint').textContent = histTotal ? ('共 ' + histTotal + ' 条') : '';
    } catch (e) {
      $('histBody').innerHTML =
        '<tr><td colspan="7" class="muted">加载失败：' + esc(e.message) + '</td></tr>';
    }
  }

  async function loadDates() {
    try {
      const d = await api('/api/dates?days=30');
      const sel = $('histDate');
      const cur = sel.value;
      sel.innerHTML = '<option value="">全部</option>' +
        (d.dates || []).map(function (x) {
          return '<option value="' + esc(x.date) + '">' + esc(x.date) +
            ' · ' + x.total + ' 件' + (x.ng ? ' / ' + x.ng + ' NG' : '') +
            '</option>';
        }).join('');
      sel.value = cur;
    } catch (_) { /* 日期列表失败不影响主流程 */ }
  }

  /* 纯 CSS 柱状图。不引图表库 —— 产线可能连 npm 都没有，
     而且一张趋势图不值得多拉 200KB 的 js。 */
  function renderChart(hours) {
    const box = $('chartHours');
    if (!hours.length) {
      box.innerHTML = '';
      $('chartHint').textContent = '暂无趋势数据（明细保留 7 天，更早的只有小时聚合）';
      return;
    }
    const maxT = Math.max.apply(null, hours.map(function (x) { return x.total || 1; }));
    box.innerHTML = hours.map(function (x) {
      const t = x.total || 0;
      const okH = (x.ok / Math.max(maxT, 1) * 100).toFixed(1);
      const ngH = (x.ng / Math.max(maxT, 1) * 100).toFixed(1);
      const label = x.hour.slice(-2) + ':00';
      return '<div class="bar-col">' +
        '<div class="bar-tip">' + label + ' 共' + t +
          ' 良' + x.ok + ' 不' + x.ng + '</div>' +
        '<div class="bar-seg ng" style="height:' + ngH + '%"></div>' +
        '<div class="bar-seg ok" style="height:' + okH + '%"></div>' +
        '</div>';
    }).join('');
    $('chartHint').textContent = '每根柱子是一个小时，绿=合格 红=不合格（悬停看数字）';
  }

  $('btnExport').onclick = function () {
    // CSV 由后端生成，这里直接开新窗口下载
    window.open('/api/export', '_blank');
  };

  /* 漂移告警轮询。
     ★ 60 秒一次：更密没意义（漂移是趋势，不是事件），
       更疏会让"出问题到看见"的间隔太长。 */
  pollDrift();
  setInterval(pollDrift, 60000);

  // 键盘快捷键（工程师调试用）：空格暂停/继续
  document.addEventListener('keydown', function (e) {
    if (e.code === 'Space' && !e.target.matches('input,select,textarea')) {
      e.preventDefault();
      $('btnPause').click();
    }
  });

})();
