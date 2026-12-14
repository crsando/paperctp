(() => {
  "use strict";

  const STORAGE_KEY = "paperctp.selectedAccount";
  const OFFSET_LABELS = {
    open: "开仓",
    close: "平仓",
    close_today: "平今",
    close_yesterday: "平昨",
  };
  const BUCKET_LABELS = {
    today: "今仓",
    yesterday: "昨仓",
    combined: "合并",
  };

  const state = {
    snapshot: null,
    selectedAccount: loadStoredAccount(),
    activeTab: "orders",
    quotesFilter: "",
    quotesData: null,
    quotesTimer: null,
    chartMetric: "balance",
    chartScope: "all",
    activity: null,
    activityKey: null,
    activitySig: null,
    historySig: null,
    lastHistoryFetch: 0,
    chartMeta: null,
    timerId: null,
    intervalMs: 2000,
    inflight: false,
  };

  const $ = (id) => document.getElementById(id);

  function loadStoredAccount() {
    try {
      return window.localStorage.getItem(STORAGE_KEY) || null;
    } catch (_) {
      return null;
    }
  }

  function saveStoredAccount(key) {
    try {
      if (key) window.localStorage.setItem(STORAGE_KEY, key);
      else window.localStorage.removeItem(STORAGE_KEY);
    } catch (_) {
      // Ignore storage errors in private browsing modes.
    }
  }

  function esc(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function accountKey(acct) {
    return `${acct.broker}/${acct.user}`;
  }

  function fmtMoney(str, signed = false) {
    const num = Number(str);
    if (!Number.isFinite(num)) return esc(str ?? "-");
    const abs = Math.abs(num).toLocaleString("en-US", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
    if (num < 0) return `-${abs}`;
    if (signed && num > 0) return `+${abs}`;
    return abs;
  }

  function fmtAxisMoney(num) {
    if (!Number.isFinite(num)) return "-";
    const abs = Math.abs(num);
    if (abs >= 1e8) return `${(num / 1e8).toFixed(2)}亿`;
    if (abs >= 1e5) return `${(num / 1e4).toFixed(2)}万`;
    return num.toLocaleString("en-US", {
      minimumFractionDigits: 0,
      maximumFractionDigits: 2,
    });
  }

  function fmtTime(ts, multiDay) {
    const d = new Date(Number(ts) * 1000);
    if (Number.isNaN(d.getTime())) return "-";
    const pad = (n) => String(n).padStart(2, "0");
    const hms = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
    if (!multiDay) return hms;
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function fmtDateTime(ts) {
    const d = new Date(Number(ts) * 1000);
    if (Number.isNaN(d.getTime())) return "-";
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }

  function pnlClass(str) {
    const num = Number(str);
    if (!Number.isFinite(num) || num === 0) return "pnl-zero";
    return num > 0 ? "pnl-pos" : "pnl-neg";
  }

  function riskClass(ratioStr) {
    const ratio = Number(ratioStr);
    if (!Number.isFinite(ratio)) return "";
    if (ratio >= 0.85) return "risk-danger";
    if (ratio >= 0.70) return "risk-warn";
    return "";
  }

  function fmtUptime(seconds) {
    const s = Math.max(0, Number(seconds) || 0);
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    const sec = s % 60;
    if (d > 0) return `${d}d ${h}h`;
    if (h > 0) return `${h}h ${m}m`;
    if (m > 0) return `${m}m ${sec}s`;
    return `${sec}s`;
  }

  function setError(message) {
    const banner = $("error-banner");
    const dot = $("status-dot");
    const text = $("status-text");
    if (message) {
      banner.textContent = message;
      banner.classList.remove("hidden");
      dot.className = "status-dot offline";
      text.textContent = "连接异常";
    } else {
      banner.classList.add("hidden");
      dot.className = "status-dot online";
      text.textContent = "运行中";
    }
  }

  function renderServerMeta(server) {
    $("meta-day").textContent = server.trading_day || "-";
    $("meta-uptime").textContent = fmtUptime(server.uptime_sec);
    $("meta-clients").textContent = String(server.clients);
    $("meta-rev").textContent = `#${server.revision}`;
    const replayWrap = $("meta-replay-wrap");
    if (server.replay_total > 0) {
      replayWrap.classList.remove("hidden");
      $("meta-replay").textContent = `${server.replay_cursor}/${server.replay_total}`;
    } else {
      replayWrap.classList.add("hidden");
    }
    const now = new Date();
    $("updated-at").textContent = now.toTimeString().slice(0, 8);
  }

  function ensureSelection(accounts) {
    if (!accounts.length) {
      state.selectedAccount = null;
      return;
    }
    const exists = accounts.some((a) => accountKey(a) === state.selectedAccount);
    if (!exists) {
      state.selectedAccount = accountKey(accounts[0]);
      saveStoredAccount(state.selectedAccount);
    }
  }

  function renderAccountSelector(accounts) {
    const select = $("account-select");
    $("account-count-badge").textContent = `已登记 ${accounts.length} 个账户`;

    if (!accounts.length) {
      select.disabled = true;
      select.innerHTML = `<option value="">暂无系统登记账户</option>`;
      return;
    }

    select.disabled = false;
    select.innerHTML = accounts
      .map((acct) => {
        const key = accountKey(acct);
        const lots = acct.counts.position_lots;
        const posText = lots > 0 ? `${lots}手` : "空仓";
        const label = `${acct.broker} / ${acct.user}  —  权益 ${fmtMoney(acct.funds.balance)} · ${posText}`;
        return `<option value="${esc(key)}">${esc(label)}</option>`;
      })
      .join("");
    select.value = state.selectedAccount;
  }

  function renderFunds(acct, server) {
    const f = acct.funds;
    $("detail-account-label").textContent = `${acct.broker} / ${acct.user}`;
    $("mark-mode-hint").textContent = server.mark_on_roll
      ? "结算口径：逐日盯市（mark_on_roll=true）"
      : "结算口径：成本结转（mark_on_roll=false）";

    const dayPctSign = Number(f.day_pnl_pct) > 0 ? "+" : "";
    const kpis = [
      {
        label: "动态权益（余额）",
        value: fmtMoney(f.balance),
        cls: "",
        sub: `当日 ${fmtMoney(f.day_pnl, true)} (${dayPctSign}${f.day_pnl_pct}%)`,
        subCls: pnlClass(f.day_pnl),
      },
      {
        label: "可用资金",
        value: fmtMoney(f.available),
        cls: Number(f.available) < 0 ? "risk-danger" : "",
        sub: `上日权益 ${fmtMoney(f.pre_balance)}`,
        subCls: "",
      },
      {
        label: "风险度",
        value: `${esc(f.risk_ratio_pct)}%`,
        cls: riskClass(f.risk_ratio),
        sub: `保证金 ${fmtMoney(Number(f.margin) + Number(f.frozen_margin))}`,
        subCls: "",
      },
      {
        label: "持仓浮盈",
        value: fmtMoney(f.position_profit, true),
        cls: pnlClass(f.position_profit),
        sub: `持仓 ${acct.counts.position_lots} 手`,
        subCls: "",
      },
      {
        label: "平仓盈亏",
        value: fmtMoney(f.close_profit, true),
        cls: pnlClass(f.close_profit),
        sub: `当日成交 ${acct.counts.trades} 笔`,
        subCls: "",
      },
      {
        label: "当日手续费",
        value: fmtMoney(f.commission),
        cls: "",
        sub: `冻结手续费 ${fmtMoney(f.frozen_commission)}`,
        subCls: "",
      },
    ];

    $("kpi-grid").innerHTML = kpis
      .map(
        (item) =>
          `<div class="kpi-card">` +
            `<div class="kpi-label">${esc(item.label)}</div>` +
            `<div class="kpi-value num ${item.cls}">${item.value}</div>` +
            `<div class="kpi-sub num ${item.subCls}">${item.sub}</div>` +
          `</div>`
      )
      .join("");

    $("secondary-strip").innerHTML = [
      `占用保证金<strong class="num">${fmtMoney(f.margin)}</strong>`,
      `冻结保证金<strong class="num">${fmtMoney(f.frozen_margin)}</strong>`,
      `冻结手续费<strong class="num">${fmtMoney(f.frozen_commission)}</strong>`,
      `上日权益<strong class="num">${fmtMoney(f.pre_balance)}</strong>`,
      `活动委托<strong class="num">${acct.counts.active_orders} 笔</strong>`,
    ]
      .map((html) => `<span class="secondary-item">${html}</span>`)
      .join("");
  }

  function renderEquityChart(history, server) {
    const stage = $("chart-stage");
    const statsEl = $("chart-stats");
    const countEl = $("chart-points-count");
    const tooltip = $("chart-tooltip");
    tooltip.classList.add("hidden");
    state.chartMeta = null;

    const raw = Array.isArray(history) ? history : [];
    const points =
      state.chartScope === "today" && server && server.trading_day
        ? raw.filter((p) => p.trading_day === server.trading_day)
        : raw;

    countEl.textContent = `${points.length} 点`;
    if (!points.length) {
      statsEl.innerHTML = `<span class="chart-stat">暂无历史净值记录</span>`;
      stage.innerHTML = `<div class="empty-cell">等待账户产生净值记录</div>`;
      return;
    }

    const field = state.chartMetric === "available" ? "available" : "balance";
    const values = points.map((p) => Number(p[field]));
    const firstVal = values[0];
    const lastVal = values[values.length - 1];
    const change = lastVal - firstVal;
    const changePct = firstVal > 0 ? (change / firstVal) * 100 : 0;

    let minVal = values[0];
    let maxVal = values[0];
    let peak = values[0];
    let maxDD = 0;
    for (const v of values) {
      if (v < minVal) minVal = v;
      if (v > maxVal) maxVal = v;
      if (v > peak) peak = v;
      if (peak > 0) {
        const dd = ((peak - v) / peak) * 100;
        if (dd > maxDD) maxDD = dd;
      }
    }

    const changePctSign = changePct > 0 ? "+" : "";
    statsEl.innerHTML = [
      `区间起始<strong class="num">${fmtMoney(firstVal)}</strong>`,
      `最新<strong class="num">${fmtMoney(lastVal)}</strong>`,
      `区间变动<strong class="num ${pnlClass(change)}">${fmtMoney(change, true)} (${changePctSign}${changePct.toFixed(2)}%)</strong>`,
      `区间最高<strong class="num">${fmtMoney(maxVal)}</strong>`,
      `区间最低<strong class="num">${fmtMoney(minVal)}</strong>`,
      `最大回撤<strong class="num ${maxDD >= 5 ? "risk-warn" : ""}">${maxDD.toFixed(2)}%</strong>`,
    ]
      .map((html) => `<span class="chart-stat">${html}</span>`)
      .join("");

    const W = 920;
    const H = 230;
    const padL = 74;
    const padR = 20;
    const padT = 16;
    const padB = 30;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    let yMin = minVal;
    let yMax = maxVal;
    if (yMax === yMin) {
      const span = Math.max(Math.abs(yMax) * 0.005, 100);
      yMin -= span;
      yMax += span;
    } else {
      const margin = (yMax - yMin) * 0.12;
      yMin -= margin;
      yMax += margin;
    }

    const xOf = (idx) =>
      points.length === 1 ? padL + plotW * 0.5 : padL + (idx / (points.length - 1)) * plotW;
    const yOf = (val) => padT + ((yMax - val) / (yMax - yMin)) * plotH;

    const coords = points.map((p, i) => ({
      x: xOf(i),
      y: yOf(values[i]),
      val: values[i],
      point: p,
    }));

    const strokeColor = change > 0 ? "#dc2626" : change < 0 ? "#059669" : "#2563eb";
    const fillTop = change > 0 ? "rgba(220, 38, 38, 0.16)" : change < 0 ? "rgba(5, 150, 105, 0.16)" : "rgba(37, 99, 235, 0.14)";
    const fillBottom = "rgba(255, 255, 255, 0.0)";

    // Y gridlines (4 ticks)
    const yTicks = 4;
    const gridParts = [];
    for (let i = 0; i <= yTicks; i++) {
      const ratio = i / yTicks;
      const val = yMax - ratio * (yMax - yMin);
      const y = padT + ratio * plotH;
      gridParts.push(
        `<line class="chart-grid-line" x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" />` +
        `<text class="chart-axis-text" x="${padL - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end">${esc(fmtAxisMoney(val))}</text>`
      );
    }

    // Baseline dashed line at first value
    const baseY = yOf(firstVal);
    gridParts.push(
      `<line class="chart-base-line" x1="${padL}" y1="${baseY.toFixed(1)}" x2="${W - padR}" y2="${baseY.toFixed(1)}" />`
    );

    // X axis labels
    const uniqueDays = new Set(points.map((p) => p.trading_day));
    const multiDay = uniqueDays.size > 1;
    const xLabelIndices = [];
    if (points.length === 1) {
      xLabelIndices.push(0);
    } else {
      const labelCount = Math.min(5, points.length);
      for (let i = 0; i < labelCount; i++) {
        const idx = Math.round((i * (points.length - 1)) / (labelCount - 1));
        if (!xLabelIndices.includes(idx)) xLabelIndices.push(idx);
      }
    }
    const xLabels = xLabelIndices.map((idx) => {
      const c = coords[idx];
      const anchor = idx === 0 && points.length > 1 ? "start" : idx === points.length - 1 && points.length > 1 ? "end" : "middle";
      return `<text class="chart-axis-text" x="${c.x.toFixed(1)}" y="${H - 8}" text-anchor="${anchor}">${esc(fmtTime(c.point.ts, multiDay))}</text>`;
    });

    // Line & area path
    let lineMarkup = "";
    if (coords.length >= 2) {
      const poly = coords.map((c) => `${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
      const area =
        `M ${coords[0].x.toFixed(1)} ${(padT + plotH).toFixed(1)} ` +
        coords.map((c) => `L ${c.x.toFixed(1)} ${c.y.toFixed(1)}`).join(" ") +
        ` L ${coords[coords.length - 1].x.toFixed(1)} ${(padT + plotH).toFixed(1)} Z`;
      lineMarkup =
        `<path d="${area}" fill="url(#eq-grad)" />` +
        `<polyline fill="none" stroke="${strokeColor}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" points="${poly}" />`;
    }

    // Event dots when point count is modest, or always mark latest point
    const dots = [];
    if (coords.length <= 60) {
      for (const c of coords) {
        const r = c.point.event === "trade" || c.point.event === "day_roll" ? 3.5 : 2.5;
        dots.push(
          `<circle cx="${c.x.toFixed(1)}" cy="${c.y.toFixed(1)}" r="${r}" fill="#ffffff" stroke="${strokeColor}" stroke-width="1.8" />`
        );
      }
    } else {
      const last = coords[coords.length - 1];
      dots.push(
        `<circle cx="${last.x.toFixed(1)}" cy="${last.y.toFixed(1)}" r="3.5" fill="#ffffff" stroke="${strokeColor}" stroke-width="2" />`
      );
    }

    const noteHtml =
      points.length === 1
        ? `<div class="chart-note">当前为账户初始基线点；产生行情盯市变化、成交或日切后，净值曲线将自动延展</div>`
        : "";

    stage.innerHTML =
      `<svg class="equity-svg" id="equity-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">` +
        `<defs>` +
          `<linearGradient id="eq-grad" x1="0" y1="0" x2="0" y2="1">` +
            `<stop offset="0%" stop-color="${fillTop}" />` +
            `<stop offset="100%" stop-color="${fillBottom}" />` +
          `</linearGradient>` +
        `</defs>` +
        gridParts.join("") +
        lineMarkup +
        dots.join("") +
        xLabels.join("") +
        `<line id="chart-hover-line" class="chart-hover-line hidden" x1="0" y1="${padT}" x2="0" y2="${padT + plotH}" />` +
        `<circle id="chart-hover-dot" class="hidden" cx="0" cy="0" r="5" fill="${strokeColor}" stroke="#ffffff" stroke-width="2" />` +
        `<rect id="chart-hit-area" x="${padL}" y="${padT}" width="${plotW}" height="${plotH}" fill="transparent" style="cursor:crosshair" />` +
      `</svg>` +
      noteHtml;

    state.chartMeta = { W, padL, plotW, coords };
    bindChartHover();
  }

  function bindChartHover() {
    const svg = $("equity-svg");
    const hit = $("chart-hit-area");
    const hoverLine = $("chart-hover-line");
    const hoverDot = $("chart-hover-dot");
    const tooltip = $("chart-tooltip");
    const body = $("chart-body");
    if (!svg || !hit || !state.chartMeta) return;

    const showAt = (clientX) => {
      const rect = svg.getBoundingClientRect();
      if (!rect.width) return;
      const svgX = ((clientX - rect.left) / rect.width) * state.chartMeta.W;
      const { coords } = state.chartMeta;
      let nearest = coords[0];
      let bestDist = Math.abs(svgX - nearest.x);
      for (let i = 1; i < coords.length; i++) {
        const d = Math.abs(svgX - coords[i].x);
        if (d < bestDist) {
          bestDist = d;
          nearest = coords[i];
        }
      }

      hoverLine.setAttribute("x1", nearest.x.toFixed(1));
      hoverLine.setAttribute("x2", nearest.x.toFixed(1));
      hoverLine.classList.remove("hidden");
      hoverDot.setAttribute("cx", nearest.x.toFixed(1));
      hoverDot.setAttribute("cy", nearest.y.toFixed(1));
      hoverDot.classList.remove("hidden");

      const p = nearest.point;
      tooltip.innerHTML =
        `<div class="chart-tooltip-head">` +
          `<span class="num">${esc(fmtDateTime(p.ts))}</span>` +
          `<span>${esc(p.event_label || p.event)}</span>` +
        `</div>` +
        `<div class="chart-tooltip-row"><span>交易日</span><strong class="num">${esc(p.trading_day)}</strong></div>` +
        `<div class="chart-tooltip-row"><span>动态权益</span><strong class="num">${fmtMoney(p.balance)}</strong></div>` +
        `<div class="chart-tooltip-row"><span>可用资金</span><strong class="num">${fmtMoney(p.available)}</strong></div>` +
        `<div class="chart-tooltip-row"><span>持仓浮盈</span><strong class="num">${fmtMoney(p.position_profit, true)}</strong></div>` +
        `<div class="chart-tooltip-row"><span>平仓盈亏</span><strong class="num">${fmtMoney(p.close_profit, true)}</strong></div>` +
        `<div class="chart-tooltip-row"><span>占用保证金</span><strong class="num">${fmtMoney(p.margin)}</strong></div>`;
      tooltip.classList.remove("hidden");

      const bodyRect = body.getBoundingClientRect();
      const relX = clientX - bodyRect.left;
      const tipW = tooltip.offsetWidth || 220;
      const left = relX + 14 + tipW > bodyRect.width ? Math.max(8, relX - tipW - 14) : relX + 14;
      tooltip.style.left = `${left}px`;
    };

    hit.addEventListener("mousemove", (e) => showAt(e.clientX));
    hit.addEventListener("mouseleave", () => {
      hoverLine.classList.add("hidden");
      hoverDot.classList.add("hidden");
      tooltip.classList.add("hidden");
    });
  }

  function renderPositions(acct) {
    const list = acct.positions;
    $("positions-count").textContent = String(list.length);
    const tbody = $("positions-tbody");
    const tfoot = $("positions-tfoot");

    if (!list.length) {
      tbody.innerHTML = `<tr><td colspan="14" class="empty-cell">当前无持仓</td></tr>`;
      tfoot.innerHTML = "";
      return;
    }

    let sumVol = 0;
    let sumTd = 0;
    let sumYd = 0;
    let sumFrozen = 0;
    let sumProfit = 0;
    let sumMargin = 0;
    let sumCost = 0;

    tbody.innerHTML = list
      .map((p) => {
        sumVol += p.volume;
        sumTd += p.today;
        sumYd += p.yesterday;
        sumFrozen += p.frozen;
        sumProfit += Number(p.position_profit);
        sumMargin += Number(p.use_margin);
        sumCost += Number(p.position_cost);
        const dirTag =
          p.side === "long"
            ? `<span class="tag tag-long">多</span>`
            : `<span class="tag tag-short">空</span>`;
        const bucketLabel = BUCKET_LABELS[p.position_date] || p.position_date;
        return (
          `<tr>` +
            `<td class="symbol-cell">${esc(p.symbol)}</td>` +
            `<td>${esc(p.exchange)}</td>` +
            `<td>${dirTag}</td>` +
            `<td><span class="tag tag-neutral">${esc(bucketLabel)}</span></td>` +
            `<td class="num"><strong>${p.volume}</strong></td>` +
            `<td class="num">${p.today}</td>` +
            `<td class="num">${p.yesterday}</td>` +
            `<td class="num ${p.frozen > 0 ? "risk-warn" : "sub-dim"}">${p.frozen}</td>` +
            `<td class="num">${esc(p.basis ?? "-")}</td>` +
            `<td class="num sub-dim">${esc(p.open_basis ?? "-")}</td>` +
            `<td class="num">${esc(p.mark ?? "-")}</td>` +
            `<td class="num ${pnlClass(p.position_profit)}"><strong>${fmtMoney(p.position_profit, true)}</strong></td>` +
            `<td class="num">${fmtMoney(p.use_margin)}</td>` +
            `<td class="num sub-dim">${fmtMoney(p.position_cost)}</td>` +
          `</tr>`
        );
      })
      .join("");

    tfoot.innerHTML =
      `<tr>` +
        `<td colspan="4">合计（${list.length} 条记录）</td>` +
        `<td class="num">${sumVol}</td>` +
        `<td class="num">${sumTd}</td>` +
        `<td class="num">${sumYd}</td>` +
        `<td class="num">${sumFrozen}</td>` +
        `<td colspan="3"></td>` +
        `<td class="num ${pnlClass(sumProfit)}">${fmtMoney(sumProfit, true)}</td>` +
        `<td class="num">${fmtMoney(sumMargin)}</td>` +
        `<td class="num">${fmtMoney(sumCost)}</td>` +
      `</tr>`;
  }

  function fmtQuoteSide(price, volume) {
    if (price === null || price === undefined || price === "") {
      return `<span class="sub-dim">-</span>`;
    }
    return `${esc(price)} <span class="sub-dim">× ${volume}</span>`;
  }

  function renderQuotes(data) {
    const tbody = $("quotes-tbody");
    const meta = $("quotes-filter-meta");
    if (!data) {
      meta.textContent = "";
      tbody.innerHTML = `<tr><td colspan="8" class="empty-cell">加载盘口中...</td></tr>`;
      return;
    }

    const total = Number(data.total) || 0;
    const matched = Number(data.matched) || 0;
    const displayed = Array.isArray(data.quotes) ? data.quotes : [];
    $("tab-count-quotes").textContent = String(total);

    if (!total) {
      meta.textContent = "";
      tbody.innerHTML = `<tr><td colspan="8" class="empty-cell">当前暂无活跃盘口快照</td></tr>`;
      return;
    }

    const query = state.quotesFilter.trim();
    if (!displayed.length) {
      meta.textContent = `匹配 0 / ${total} 个合约`;
      tbody.innerHTML = `<tr><td colspan="8" class="empty-cell">没有匹配 “${esc(query)}” 的合约</td></tr>`;
      return;
    }

    if (matched > displayed.length) {
      meta.textContent = `显示前 ${displayed.length} / ${matched} 个合约（输入合约或交易所快速筛选）`;
    } else if (query) {
      meta.textContent = `匹配 ${matched} / ${total} 个合约`;
    } else {
      meta.textContent = `共 ${total} 个合约`;
    }

    tbody.innerHTML = displayed
      .map(
        (q) =>
          `<tr>` +
            `<td class="symbol-cell">${esc(q.symbol)}</td>` +
            `<td>${esc(q.exchange)}</td>` +
            `<td class="num"><strong>${esc(q.last)}</strong></td>` +
            `<td class="num">${fmtQuoteSide(q.bid, q.bid_volume)}</td>` +
            `<td class="num">${fmtQuoteSide(q.ask, q.ask_volume)}</td>` +
            `<td class="num sub-dim">${esc(q.lower)} / ${esc(q.upper)}</td>` +
            `<td class="num sub-dim">${q.multiplier} / ${esc(q.tick)}</td>` +
            `<td class="num sub-dim">${esc(q.time)}</td>` +
          `</tr>`
      )
      .join("");
  }

  function orderStatusTag(order) {
    if (order.status === "0") return `<span class="tag tag-done">${esc(order.status_label)}</span>`;
    if (order.status === "b") return `<span class="tag tag-cond">${esc(order.status_label)}</span>`;
    if (order.is_live) return `<span class="tag tag-live">${esc(order.status_label)}</span>`;
    return `<span class="tag tag-canceled">${esc(order.status_label)}</span>`;
  }

  function dirOffsetHtml(direction, offset) {
    const dir =
      direction === "buy"
        ? `<span class="tag tag-long">买</span>`
        : `<span class="tag tag-short">卖</span>`;
    const off = OFFSET_LABELS[offset] || offset;
    return `${dir} <span class="sub-dim">${esc(off)}</span>`;
  }

  function renderActivity(activity, acct, server) {
    const ordersCount = acct ? acct.counts.orders : 0;
    const tradesCount = acct ? acct.counts.trades : 0;
    const settleCount = acct ? acct.counts.settlements : 0;
    $("tab-count-orders").textContent = String(ordersCount);
    $("tab-count-trades").textContent = String(tradesCount);
    $("tab-count-settlements").textContent = String(settleCount);

    const ordersBody = $("orders-tbody");
    const tradesBody = $("trades-tbody");
    const settleBody = $("settlements-tbody");

    if (!acct) {
      ordersBody.innerHTML = `<tr><td colspan="8" class="empty-cell">暂无已登记账户</td></tr>`;
      tradesBody.innerHTML = `<tr><td colspan="8" class="empty-cell">暂无已登记账户</td></tr>`;
      settleBody.innerHTML = `<tr><td colspan="9" class="empty-cell">暂无已登记账户</td></tr>`;
      return;
    }

    if (!activity) {
      ordersBody.innerHTML = `<tr><td colspan="8" class="empty-cell">加载中...</td></tr>`;
      tradesBody.innerHTML = `<tr><td colspan="8" class="empty-cell">加载中...</td></tr>`;
      settleBody.innerHTML = `<tr><td colspan="9" class="empty-cell">加载中...</td></tr>`;
      renderEquityChart([], server);
      return;
    }

    renderEquityChart(activity.history, server);

    if (!activity.orders.length) {
      ordersBody.innerHTML = `<tr><td colspan="8" class="empty-cell">当日无委托记录</td></tr>`;
    } else {
      ordersBody.innerHTML = activity.orders
        .map((o) => {
          const priceLabel = o.price_type === "limit" ? esc(o.price) : (o.price_type === "any_price" ? "市价" : "最新价");
          const condLabel = o.condition ? ` 条件 ${esc(o.condition)}${esc(o.stop_price)}` : "";
          return (
            `<tr>` +
              `<td class="num sub-dim">${esc(o.time)}</td>` +
              `<td class="symbol-cell">${esc(o.symbol)} <span class="sub-dim">${esc(o.exchange)}</span></td>` +
              `<td>${dirOffsetHtml(o.direction, o.offset)}</td>` +
              `<td><span class="tag tag-neutral">${esc(o.tif)}</span>${condLabel}</td>` +
              `<td class="num">${priceLabel}</td>` +
              `<td class="num">${o.traded} / ${o.volume}</td>` +
              `<td>${orderStatusTag(o)}</td>` +
              `<td class="num sub-dim">${esc(o.sysid)} / ${esc(o.ref)} / s${esc(o.session_id)}</td>` +
            `</tr>`
          );
        })
        .join("");
    }

    if (!activity.trades.length) {
      tradesBody.innerHTML = `<tr><td colspan="8" class="empty-cell">当日无成交记录</td></tr>`;
    } else {
      tradesBody.innerHTML = activity.trades
        .map(
          (t) =>
            `<tr>` +
              `<td class="num sub-dim">${esc(t.time)}</td>` +
              `<td class="num">${esc(t.trade_id)}</td>` +
              `<td class="symbol-cell">${esc(t.symbol)}</td>` +
              `<td>${esc(t.exchange)}</td>` +
              `<td>${dirOffsetHtml(t.direction, t.offset)}</td>` +
              `<td class="num"><strong>${esc(t.price)}</strong></td>` +
              `<td class="num">${t.volume}</td>` +
              `<td class="num sub-dim">${esc(t.sysid)} / ${esc(t.ref)}</td>` +
            `</tr>`
        )
        .join("");
    }

    if (!activity.settlements.length) {
      settleBody.innerHTML = `<tr><td colspan="9" class="empty-cell">暂无历史日结记录</td></tr>`;
    } else {
      settleBody.innerHTML = activity.settlements
        .map(
          (s) =>
            `<tr>` +
              `<td class="num"><strong>${esc(s.trading_day)}</strong></td>` +
              `<td class="num">${fmtMoney(s.pre_balance)}</td>` +
              `<td class="num"><strong>${fmtMoney(s.balance)}</strong></td>` +
              `<td class="num">${fmtMoney(s.available)}</td>` +
              `<td class="num">${fmtMoney(s.margin)}</td>` +
              `<td class="num ${pnlClass(s.close_profit)}">${fmtMoney(s.close_profit, true)}</td>` +
              `<td class="num ${pnlClass(s.position_profit)}">${fmtMoney(s.position_profit, true)}</td>` +
              `<td class="num">${fmtMoney(s.commission)}</td>` +
              `<td class="num ${pnlClass(s.variation)}">${fmtMoney(s.variation, true)}</td>` +
            `</tr>`
        )
        .join("");
    }
  }

  function currentAccount() {
    if (!state.snapshot || !state.selectedAccount) {
      return null;
    }
    return state.snapshot.accounts.find((a) => accountKey(a) === state.selectedAccount) || null;
  }

  function renderAll() {
    const snap = state.snapshot;
    if (!snap) return;

    renderServerMeta(snap.server);
    ensureSelection(snap.accounts);
    renderAccountSelector(snap.accounts);
    $("tab-count-quotes").textContent = String(snap.server.quotes ?? 0);
    if (state.activeTab === "quotes" && state.quotesData) {
      renderQuotes(state.quotesData);
    }

    const emptyBox = $("empty-accounts");
    const detailSection = $("account-detail");

    if (!snap.accounts.length) {
      emptyBox.classList.remove("hidden");
      detailSection.classList.add("hidden");
      renderActivity(null, null, snap.server);
      return;
    }

    const acct = currentAccount();
    emptyBox.classList.add("hidden");
    detailSection.classList.remove("hidden");
    renderFunds(acct, snap.server);
    renderPositions(acct);
    renderActivity(state.activityKey === accountKey(acct) ? state.activity : null, acct, snap.server);
  }

  function activitySignature(acct, server) {
    const c = acct.counts;
    return `${server.trading_day}:${c.orders}:${c.trades}:${c.active_orders}:${c.settlements}`;
  }

  function historySignature(acct, server) {
    return `${server.trading_day}:${acct.funds.balance}:${acct.funds.available}`;
  }

  async function fetchQuotes() {
    const q = state.quotesFilter.trim();
    const params = new URLSearchParams({ limit: "200" });
    if (q) params.set("q", q);
    const resp = await fetch(`/api/quotes?${params.toString()}`, { cache: "no-store" });
    if (!resp.ok) {
      throw new Error(`Quotes HTTP ${resp.status}`);
    }
    const data = await resp.json();
    if (state.quotesFilter.trim() === q) {
      state.quotesData = data;
      renderQuotes(data);
    }
  }

  async function fetchActivity(acct, server) {
    const key = accountKey(acct);
    const sig = activitySignature(acct, server);
    const hSig = historySignature(acct, server);
    if (state.activityKey === key && state.activitySig === sig && state.activity) {
      const now = Date.now();
      if (state.historySig !== hSig && now - state.lastHistoryFetch >= 5000) {
        const histUrl = `/api/accounts/${encodeURIComponent(acct.broker)}/${encodeURIComponent(acct.user)}/history?limit=500`;
        const resp = await fetch(histUrl, { cache: "no-store" });
        if (resp.ok) {
          const data = await resp.json();
          if (state.selectedAccount === key && state.activity) {
            state.activity.history = data.points || [];
            state.historySig = hSig;
            state.lastHistoryFetch = now;
            renderEquityChart(state.activity.history, state.snapshot.server);
          }
        }
      }
      return;
    }
    const url = `/api/accounts/${encodeURIComponent(acct.broker)}/${encodeURIComponent(acct.user)}/activity`;
    const resp = await fetch(url, { cache: "no-store" });
    if (!resp.ok) {
      if (resp.status === 404) {
        state.activity = null;
        state.activityKey = null;
        return;
      }
      throw new Error(`Activity HTTP ${resp.status}`);
    }
    const data = await resp.json();
    if (state.selectedAccount === key) {
      state.activity = data;
      state.activityKey = key;
      state.activitySig = sig;
      state.historySig = hSig;
      state.lastHistoryFetch = Date.now();
      renderActivity(data, currentAccount(), state.snapshot.server);
    }
  }

  async function refresh() {
    if (state.inflight) return;
    state.inflight = true;
    try {
      const resp = await fetch("/api/snapshot?quotes=0", { cache: "no-store" });
      if (!resp.ok) {
        throw new Error(`HTTP ${resp.status}`);
      }
      state.snapshot = await resp.json();
      setError("");
      renderAll();
      const acct = currentAccount();
      if (acct) {
        await fetchActivity(acct, state.snapshot.server);
      }
      if (state.activeTab === "quotes") {
        await fetchQuotes();
      }
    } catch (err) {
      setError(`获取模拟盘数据失败：${err.message || err}`);
    } finally {
      state.inflight = false;
    }
  }

  function schedule() {
    if (state.timerId !== null) {
      clearInterval(state.timerId);
      state.timerId = null;
    }
    if (state.intervalMs > 0) {
      state.timerId = setInterval(refresh, state.intervalMs);
    }
  }

  function switchTab(tabName) {
    state.activeTab = tabName;
    document.querySelectorAll(".tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tabName);
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("hidden", panel.id !== `panel-${tabName}`);
    });
    if (tabName === "quotes") {
      if (!state.quotesData) {
        renderQuotes(null);
      }
      fetchQuotes().catch((err) => setError(`获取盘口快照失败：${err.message || err}`));
    }
  }

  $("account-select").addEventListener("change", (event) => {
    const next = event.target.value || null;
    state.selectedAccount = next;
    saveStoredAccount(next);
    state.activitySig = null;
    state.historySig = null;
    state.lastHistoryFetch = 0;
    renderAll();
    const acct = currentAccount();
    if (acct && state.snapshot) {
      fetchActivity(acct, state.snapshot.server).catch((err) =>
        setError(`获取账户明细失败：${err.message || err}`)
      );
    }
  });

  document.addEventListener("click", (event) => {
    const tab = event.target.closest(".tab[data-tab]");
    if (tab) {
      switchTab(tab.dataset.tab);
      return;
    }

    const metricBtn = event.target.closest("[data-metric]");
    if (metricBtn) {
      state.chartMetric = metricBtn.dataset.metric;
      document.querySelectorAll("[data-metric]").forEach((b) =>
        b.classList.toggle("active", b.dataset.metric === state.chartMetric)
      );
      if (state.activity && state.snapshot) {
        renderEquityChart(state.activity.history, state.snapshot.server);
      }
      return;
    }

    const scopeBtn = event.target.closest("[data-scope]");
    if (scopeBtn) {
      state.chartScope = scopeBtn.dataset.scope;
      document.querySelectorAll("[data-scope]").forEach((b) =>
        b.classList.toggle("active", b.dataset.scope === state.chartScope)
      );
      if (state.activity && state.snapshot) {
        renderEquityChart(state.activity.history, state.snapshot.server);
      }
    }
  });

  $("refresh-btn").addEventListener("click", () => {
    state.activitySig = null;
    state.historySig = null;
    state.lastHistoryFetch = 0;
    refresh();
  });

  $("refresh-interval").addEventListener("change", (event) => {
    state.intervalMs = Number(event.target.value) || 0;
    schedule();
  });

  $("quotes-filter").addEventListener("input", (event) => {
    state.quotesFilter = event.target.value || "";
    if (state.quotesTimer !== null) {
      clearTimeout(state.quotesTimer);
    }
    state.quotesTimer = setTimeout(() => {
      state.quotesTimer = null;
      fetchQuotes().catch((err) => setError(`获取盘口快照失败：${err.message || err}`));
    }, 150);
  });

  refresh();
  schedule();
})();
