(() => {
  "use strict";

  const ALL_KEY = "__all__";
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
    selectedAccount: null,
    activeTab: "quotes",
    activity: null,
    activityKey: null,
    activityRevision: null,
    timerId: null,
    intervalMs: 2000,
    inflight: false,
  };

  const $ = (id) => document.getElementById(id);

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
    if (state.selectedAccount === ALL_KEY && accounts.length > 1) {
      return;
    }
    const exists = accounts.some((a) => accountKey(a) === state.selectedAccount);
    if (!exists) {
      state.selectedAccount = accountKey(accounts[0]);
    }
  }

  function renderAccountBar(accounts) {
    const bar = $("account-bar");
    const pills = $("account-pills");
    if (!accounts.length) {
      bar.classList.add("hidden");
      return;
    }
    bar.classList.remove("hidden");
    const items = [];
    for (const acct of accounts) {
      const key = accountKey(acct);
      const active = state.selectedAccount === key ? " active" : "";
      const lots = acct.counts.position_lots;
      items.push(
        `<button type="button" class="account-pill${active}" data-account="${esc(key)}">` +
          `<span>${esc(acct.broker)} / ${esc(acct.user)}</span>` +
          `<span class="pill-sub num">${lots > 0 ? `${lots}手` : "空仓"}</span>` +
        `</button>`
      );
    }
    if (accounts.length > 1) {
      const active = state.selectedAccount === ALL_KEY ? " active" : "";
      items.push(
        `<button type="button" class="account-pill${active}" data-account="${ALL_KEY}">` +
          `<span>全部账户汇总</span>` +
          `<span class="pill-sub num">${accounts.length}</span>` +
        `</button>`
      );
    }
    pills.innerHTML = items.join("");
  }

  function renderOverview(accounts) {
    const tbody = $("overview-tbody");
    tbody.innerHTML = accounts
      .map((acct) => {
        const f = acct.funds;
        const key = accountKey(acct);
        return (
          `<tr class="clickable" data-select-account="${esc(key)}">` +
            `<td class="symbol-cell">${esc(acct.broker)} / ${esc(acct.user)}</td>` +
            `<td class="num">${fmtMoney(f.balance)}</td>` +
            `<td class="num">${fmtMoney(f.available)}</td>` +
            `<td class="num ${riskClass(f.risk_ratio)}">${esc(f.risk_ratio_pct)}%</td>` +
            `<td class="num ${pnlClass(f.day_pnl)}">${fmtMoney(f.day_pnl, true)} <span class="sub-dim">(${Number(f.day_pnl_pct) > 0 ? "+" : ""}${esc(f.day_pnl_pct)}%)</span></td>` +
            `<td class="num ${pnlClass(f.position_profit)}">${fmtMoney(f.position_profit, true)}</td>` +
            `<td class="num ${pnlClass(f.close_profit)}">${fmtMoney(f.close_profit, true)}</td>` +
            `<td class="num">${fmtMoney(f.commission)}</td>` +
            `<td class="num">${acct.counts.position_lots}手 / ${acct.counts.active_orders}笔</td>` +
          `</tr>`
        );
      })
      .join("");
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
        label: "动态权益",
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

  function renderQuotes(quotes) {
    $("tab-count-quotes").textContent = String(quotes.length);
    const tbody = $("quotes-tbody");
    if (!quotes.length) {
      tbody.innerHTML = `<tr><td colspan="8" class="empty-cell">当前暂无活跃盘口快照</td></tr>`;
      return;
    }
    tbody.innerHTML = quotes
      .map(
        (q) =>
          `<tr>` +
            `<td class="symbol-cell">${esc(q.symbol)}</td>` +
            `<td>${esc(q.exchange)}</td>` +
            `<td class="num"><strong>${esc(q.last)}</strong></td>` +
            `<td class="num">${esc(q.bid)} <span class="sub-dim">× ${q.bid_volume}</span></td>` +
            `<td class="num">${esc(q.ask)} <span class="sub-dim">× ${q.ask_volume}</span></td>` +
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

  function renderActivity(activity, acct) {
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
      const msg = state.selectedAccount === ALL_KEY ? "请选择单个账户查看明细" : "暂无选中账户";
      ordersBody.innerHTML = `<tr><td colspan="8" class="empty-cell">${msg}</td></tr>`;
      tradesBody.innerHTML = `<tr><td colspan="8" class="empty-cell">${msg}</td></tr>`;
      settleBody.innerHTML = `<tr><td colspan="9" class="empty-cell">${msg}</td></tr>`;
      return;
    }

    if (!activity) {
      ordersBody.innerHTML = `<tr><td colspan="8" class="empty-cell">加载中...</td></tr>`;
      tradesBody.innerHTML = `<tr><td colspan="8" class="empty-cell">加载中...</td></tr>`;
      settleBody.innerHTML = `<tr><td colspan="9" class="empty-cell">加载中...</td></tr>`;
      return;
    }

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
    if (!state.snapshot || !state.selectedAccount || state.selectedAccount === ALL_KEY) {
      return null;
    }
    return state.snapshot.accounts.find((a) => accountKey(a) === state.selectedAccount) || null;
  }

  function renderAll() {
    const snap = state.snapshot;
    if (!snap) return;

    renderServerMeta(snap.server);
    ensureSelection(snap.accounts);
    renderAccountBar(snap.accounts);
    renderQuotes(snap.quotes);

    const emptyBox = $("empty-accounts");
    const overviewSection = $("overview-section");
    const detailSection = $("account-detail");

    if (!snap.accounts.length) {
      emptyBox.classList.remove("hidden");
      overviewSection.classList.add("hidden");
      detailSection.classList.add("hidden");
      renderActivity(null, null);
      return;
    }

    emptyBox.classList.add("hidden");
    if (state.selectedAccount === ALL_KEY) {
      overviewSection.classList.remove("hidden");
      detailSection.classList.add("hidden");
      renderOverview(snap.accounts);
      renderActivity(null, null);
      return;
    }

    const acct = currentAccount();
    overviewSection.classList.add("hidden");
    detailSection.classList.remove("hidden");
    renderFunds(acct, snap.server);
    renderPositions(acct);
    renderActivity(state.activityKey === accountKey(acct) ? state.activity : null, acct);
  }

  function activitySignature(acct, server) {
    const c = acct.counts;
    return `${server.revision}:${server.trading_day}:${c.orders}:${c.trades}:${c.active_orders}:${c.settlements}:${acct.funds.balance}`;
  }

  async function fetchActivity(acct, server) {
    const key = accountKey(acct);
    const sig = activitySignature(acct, server);
    if (state.activityKey === key && state.activityRevision === sig && state.activity) {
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
      state.activityRevision = sig;
      renderActivity(data, currentAccount());
    }
  }

  async function refresh() {
    if (state.inflight) return;
    state.inflight = true;
    try {
      const resp = await fetch("/api/snapshot", { cache: "no-store" });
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
  }

  document.addEventListener("click", (event) => {
    const pill = event.target.closest("[data-account]");
    if (pill) {
      state.selectedAccount = pill.dataset.account;
      renderAll();
      const acct = currentAccount();
      if (acct && state.snapshot) {
        fetchActivity(acct, state.snapshot.server).catch((err) =>
          setError(`获取账户明细失败：${err.message || err}`)
        );
      }
      return;
    }

    const row = event.target.closest("[data-select-account]");
    if (row) {
      state.selectedAccount = row.dataset.selectAccount;
      renderAll();
      const acct = currentAccount();
      if (acct && state.snapshot) {
        fetchActivity(acct, state.snapshot.server).catch((err) =>
          setError(`获取账户明细失败：${err.message || err}`)
        );
      }
      return;
    }

    const tab = event.target.closest(".tab[data-tab]");
    if (tab) {
      switchTab(tab.dataset.tab);
    }
  });

  $("refresh-btn").addEventListener("click", () => {
    state.activityRevision = null;
    refresh();
  });

  $("refresh-interval").addEventListener("change", (event) => {
    state.intervalMs = Number(event.target.value) || 0;
    schedule();
  });

  refresh();
  schedule();
})();
