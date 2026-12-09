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
          '<span class="ev-time">' + e.ts + '</span>' +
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
      if (curPage === 'stats') loadStats();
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

  $('chkNgOnly').onchange = function () { loadStats(); };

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
      const sum = await api('/api/summary');
      if (!sum.available) {
        $('kTotal').textContent = '—';
        $('chartHint').textContent = sum.hint || '统计数据不可用';
        $('reasonList').innerHTML =
          '<div class="muted">' + esc(sum.hint || '流程里没有 record 节点') + '</div>';
        $('tblBody').innerHTML =
          '<tr><td colspan="6" class="muted">无数据</td></tr>';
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

      // 明细
      const rq = await api('/api/recent?limit=200&ng=' + ($('chkNgOnly').checked ? 1 : 0));
      const rows = rq.rows || [];
      if (!rows.length) {
        $('tblBody').innerHTML = '<tr><td colspan="6" class="muted">暂无记录</td></tr>';
      } else {
        detailRows = rows;
        $('tblBody').innerHTML = rows.map(function (r, i) {
          return '<tr class="row-clickable" data-idx="' + i + '">' +
            '<td class="mono">' + esc((r.ts || '').slice(11)) + '</td>' +
            '<td>' + esc(r.shift || '') + '</td>' +
            '<td class="' + (r.ok ? 'tag-ok' : 'tag-ng') + '">' +
              (r.ok ? 'OK' : 'NG') + '</td>' +
            '<td>' + esc(r.reason || '') + '</td>' +
            '<td class="mono">' + (r.ms || 0) + 'ms</td>' +
            '<td class="mono">' + esc(r.text || '') + '</td>' +
            '</tr>';
        }).join('');
      }
    } catch (e) {
      $('chartHint').textContent = '加载失败：' + e.message;
    }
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

  // 键盘快捷键（工程师调试用）：空格暂停/继续
  document.addEventListener('keydown', function (e) {
    if (e.code === 'Space' && !e.target.matches('input,select,textarea')) {
      e.preventDefault();
      $('btnPause').click();
    }
  });

})();
