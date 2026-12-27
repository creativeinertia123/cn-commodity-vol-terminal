(function () {
  const payload = window.VIEW_DATA || {};
  const view = payload.view || { products: {}, registry_options: [], health_rows: [], candidate_index: [] };
  const panels = payload.panels || [];
  const guideText = payload.guide || "";
  const products = view.products || {};
  const productIds = Object.keys(products);
  const state = { tab: readTabFromHash(), product: "SC", mode: readModeFromQuery() };

  const stage = document.getElementById("stage");
  const statusLine = document.getElementById("status-line");
  const registrySelect = document.getElementById("registry-select");
  const stateSelect = document.getElementById("state-select");
  const commandInput = document.getElementById("command-input");
  const tabs = Array.from(document.querySelectorAll(".tab"));

  function readTabFromHash() {
    const m = (window.location.hash || "").match(/tab=([a-z_]+)/);
    return m ? m[1] : "vol";
  }

  function readModeFromQuery() {
    const q = new URLSearchParams(window.location.search).get("state");
    return ["full", "loading", "empty", "error"].includes(q) ? q : "full";
  }

  function make(tag, attrs, text) {
    const node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        if (k === "class") node.className = attrs[k];
        else if (k === "dataset") Object.assign(node.dataset, attrs[k]);
        else node.setAttribute(k, attrs[k]);
      });
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function svgEl(tag, attrs) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    Object.keys(attrs || {}).forEach(function (k) { node.setAttribute(k, attrs[k]); });
    return node;
  }

  function isNumericCell(v) {
    return /^-?\d+(\.\d+)?$/.test(String(v == null ? "" : v).trim());
  }

  function buildTable(headers, rows) {
    const wrap = make("div", { class: "table-wrap" });
    const table = make("table");
    const thead = make("thead");
    const trh = make("tr");
    const numCols = {};
    headers.forEach(function (h, i) {
      const sample = rows.length ? rows[0][i] : "";
      const numeric = isNumericCell(sample);
      numCols[i] = numeric;
      trh.appendChild(make("th", numeric ? { scope: "col", class: "num" } : { scope: "col" }, h));
    });
    thead.appendChild(trh);
    table.appendChild(thead);
    const tbody = make("tbody");
    rows.forEach(function (r) {
      const tr = make("tr");
      headers.forEach(function (_, i) {
        const val = r[i] == null ? "" : r[i];
        tr.appendChild(make("td", numCols[i] ? { class: "num" } : {}, val));
      });
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    wrap.appendChild(table);
    return wrap;
  }

  function buildCurveChart(p) {
    const box = make("div", { class: "chart-box" });
    const svg = svgEl("svg", { viewBox: "0 0 320 220", class: "chart-svg", role: "img", "aria-label": "Smile curves for selected product" });
    const ns = "http://www.w3.org/2000/svg";
    for (let gy = 30; gy <= 190; gy += 40) {
      svg.appendChild(svgEl("line", { x1: 38, y1: gy, x2: 306, y2: gy, stroke: "var(--color-rule)", "stroke-width": 1 }));
    }
    const lines = ((view.products[state.product] || {}).vol || {}).chart || {};
    const polylines = lines.polylines || [];
    let allX = [], allY = [];
    polylines.forEach(function (pl) {
      (pl.points || []).forEach(function (pt) { allX.push(Number(pt[0])); allY.push(Number(pt[1])); });
    });
    if (!allX.length) {
      allX = [0, 1]; allY = [0, 1];
    }
    const minX = Math.min.apply(null, allX), maxX = Math.max.apply(null, allX);
    const minY = Math.min.apply(null, allY), maxY = Math.max.apply(null, allY);
    const dx = Math.max(maxX - minX, 1e-6), dy = Math.max(maxY - minY, 1e-6);
    const colors = ["var(--color-accent)", "var(--color-muted)", "var(--color-ink-2)", "var(--color-ok)", "var(--color-risk)", "var(--color-accent)"];
    polylines.slice(0, 6).forEach(function (pl, idx) {
      const pts = (pl.points || []).map(function (pt) {
        const sx = 38 + ((Number(pt[0]) - minX) / dx) * 268;
        const sy = 190 - ((Number(pt[1]) - minY) / dy) * 155;
        return sx.toFixed(1) + "," + sy.toFixed(1);
      }).join(" ");
      svg.appendChild(svgEl("polyline", { points: pts, fill: "none", stroke: colors[idx % colors.length], "stroke-width": 2 }));
    });
    svg.appendChild(svgEl("text", { x: 306, y: 210, "text-anchor": "end" })).textContent = minX.toFixed(0) + " to " + maxX.toFixed(0);
    svg.appendChild(svgEl("text", { x: 38, y: 24 })).textContent = (maxY * 100).toFixed(1) + " vol pct";
    svg.appendChild(svgEl("text", { x: 38, y: 210 })).textContent = (minY * 100).toFixed(1) + " vol pct";
    box.appendChild(svg);
    return box;
  }

  function writeHash() {
    const next = "#tab=" + state.tab;
    if (window.location.hash !== next) window.history.replaceState(null, "", next);
  }

  function refreshStatus(connectedOverride) {
    const connected = connectedOverride === undefined ? true : connectedOverride;
    const prod = products[state.product];
    const iso = prod && prod.meta && prod.meta.as_of ? String(prod.meta.as_of) : String(view.updated_at || "");
    const parts = iso.slice(0, 10).split("-");
    const dmy = parts.length === 3 ? (parseInt(parts[2], 10) + "-" + parseInt(parts[1], 10) + "-" + parts[0]) : "27-12-2026";
    statusLine.textContent = "Engine " + (connected ? "connected" : "disconnected") + " my lord, " + state.product + " @ " + dmy;
  }

  function render() {
    writeHash();
    tabs.forEach(function (b) { b.setAttribute("aria-selected", b.dataset.tab === state.tab ? "true" : "false"); });
    if (stateSelect.value !== state.mode) stateSelect.value = state.mode;
    stage.textContent = "";
    const panelSpec = panels.find(function (p) { return p.id === state.tab; });
    const headingText = state.tab === "guide" ? "Desk Guide" : (panelSpec ? panelSpec.title : "Vol Surface");
    stage.appendChild(make("h1", { class: "heading" }, headingText));

    if (state.mode === "loading") {
      refreshStatus();
      const wrap = make("div", { class: "state-block", "aria-busy": "true" });
      for (let i = 0; i < 8; i += 1) wrap.appendChild(make("div", { class: "skel-row" }));
      stage.appendChild(wrap);
      return;
    }
    if (state.mode === "error") {
      refreshStatus(false);
      const box = make("div", { class: "state-block" });
      box.appendChild(make("p", { class: "lead" }, "WebSocket disconnected from ws://127.0.0.1:8765. Last archived TqSdk state is retained while reconnect runs."));
      const row = make("div", { class: "action-row" });
      const retry = make("button", { type: "button", class: "control", style: "width:auto;padding:0 16px;" }, "Retry connection");
      retry.addEventListener("click", function () { state.mode = "full"; stateSelect.value = "full"; render(); });
      row.appendChild(retry);
      box.appendChild(row);
      stage.appendChild(box);
      return;
    }
    if (state.mode === "empty") {
      refreshStatus();
      const box = make("div", { class: "state-block" });
      box.appendChild(make("p", { class: "lead" }, "No volatility rows for this selection. Reset to SC to restore the verified baseline product."));
      const row = make("div", { class: "action-row" });
      const reset = make("button", { type: "button", class: "control", style: "width:auto;padding:0 16px;" }, "Reset to SC");
      reset.addEventListener("click", function () { state.mode = "full"; state.product = "SC"; registrySelect.value = "SC"; render(); });
      row.appendChild(reset);
      box.appendChild(row);
      stage.appendChild(box);
      return;
    }

    const prod = products[state.product];
    if (state.tab === "guide") {
      refreshStatus();
      stage.appendChild(make("div", { class: "guide-text" }, guideText));
      return;
    }
    if (state.tab === "health") {
      refreshStatus();
      const cols = (panelSpec ? panelSpec.labels : []).slice();
      stage.appendChild(buildTable(cols, view.health_rows || []));
      return;
    }
    if (state.tab === "candidates") {
      const cands = (view.candidate_index || []).map(function (c) { return c.row || []; });
      refreshStatus(cands.length + " active candidates");
      stage.appendChild(buildTable(panelSpec.labels, cands.length ? cands : (prod ? prod.candidates.rows : [])));
      return;
    }
    if (!prod) {
      refreshStatus(state.product + " calibration blocked PRODUCT_RULE_NOT_VERIFIED");
      const box = make("div", { class: "state-block" });
      box.appendChild(make("p", { class: "lead" }, state.product + " is in the TqSdk registry. Selection is saved in watchlist_user.confirmed while lifecycle calibration fails closed with PRODUCT_RULE_NOT_VERIFIED."));
      stage.appendChild(box);
      return;
    }
    const pv = prod[state.tab] || { rows: [] };
    refreshStatus(state.product + " vintage " + String(prod.meta.as_of || "").slice(0, 10));
    if (state.tab === "greeks") {
      const layout = make("div", { class: "layout single" });
      layout.appendChild(buildTable(panelSpec.labels.slice(0, 5), pv.rows || []));
      layout.appendChild(buildTable(["Expiry T", "Strike", "Delta", "Gamma", "Vega"], pv.ref_bump_rows || []));
      layout.appendChild(buildTable(["Expiry", "Delta", "Gamma", "Vega 1PCT", "Theta Day", "Rho 1PCT"], (pv.ladder || []).map(function (o) { return [o.expiry, o.delta.toFixed(4), o.gamma.toFixed(4), o.vega.toFixed(4), o.theta.toFixed(4), o.rho.toFixed(4)]; })));
      stage.appendChild(layout);
      return;
    }
    if (state.tab === "vol" || state.tab === "skew") {
      const layout = make("div", { class: "layout" });
      layout.appendChild(buildTable(panelSpec.labels, pv.rows || []));
      layout.appendChild(buildCurveChart(prod));
      stage.appendChild(layout);
      return;
    }
    stage.appendChild(buildTable(panelSpec.labels, pv.rows || []));
  }

  const opts = view.registry_options && view.registry_options.length ? view.registry_options : [{ symbol: "SC", text: "SC (INE)" }];
  opts.forEach(function (o) {
    registrySelect.appendChild(make("option", { value: o.symbol }, o.text || o.symbol));
  });
  registrySelect.value = state.product;
  stateSelect.value = state.mode;

  registrySelect.addEventListener("change", function () {
    state.product = registrySelect.value;
    state.mode = "full";
    render();
  });
  commandInput.addEventListener("keydown", function (ev) {
    if (ev.key === "Enter") {
      const val = commandInput.value.trim().toUpperCase();
      if (val) {
        const match = opts.find(function (o) { return o.symbol === val; });
        state.product = match ? val : val;
        registrySelect.value = match ? val : "SC";
        if (!match) state.product = val;
        state.mode = "full";
        render();
      }
    }
  });
  stateSelect.addEventListener("change", function () {
    state.mode = stateSelect.value;
    render();
  });
  tabs.forEach(function (b) {
    b.addEventListener("click", function () {
      state.tab = b.dataset.tab;
      render();
    });
  });
  window.addEventListener("hashchange", function () {
    state.tab = readTabFromHash();
    render();
  });
  render();
})();
