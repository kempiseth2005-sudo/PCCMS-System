/* PCCMS front-end: theme toggle, menus, tracking dialog, batch selection, SVG charts. No external libraries. */
(function () {
  "use strict";
  var $ = function (s, r) { return (r || document).querySelector(s); };
  var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };
  var NS = "http://www.w3.org/2000/svg";
  var money = function (v) { return "$" + Number(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); };
  var short = function (v) { return v >= 1000 ? "$" + (v / 1000).toFixed(v >= 10000 ? 0 : 1) + "k" : "$" + Math.round(v); };

  // ---- theme
  function setTheme(t) {
    document.documentElement.setAttribute("data-theme", t);
    try { localStorage.setItem("pccms-theme", t); } catch (e) {}
    $$("[data-theme-btn]").forEach(function (b) { b.classList.toggle("on", b.dataset.themeBtn === t); });
  }
  $$("[data-theme-btn]").forEach(function (b) { b.addEventListener("click", function () { setTheme(b.dataset.themeBtn); }); });
  $$("[data-theme-toggle]").forEach(function (b) {
    b.addEventListener("click", function () {
      setTheme(document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark");
    });
  });
  setTheme(document.documentElement.getAttribute("data-theme") || "light");

  // ---- dropdown menus
  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-menu]");
    $$(".menu.open").forEach(function (m) { if (!btn || m !== btn.closest(".menu")) m.classList.remove("open"); });
    if (btn) { btn.closest(".menu").classList.toggle("open"); e.preventDefault(); }
  });

  // ---- tracking dialog (row action "Tracking")
  var dlg = $("#tracking-dialog");
  $$("[data-tracking]").forEach(function (a) {
    a.addEventListener("click", function (e) {
      e.preventDefault();
      fetch(a.dataset.tracking, { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (d) {
        var L = JSON.parse(dlg.dataset.labels);
        $("#tr-title").textContent = d.claim_no + " — " + d.patient;
        var ul = $("#tr-list"); ul.innerHTML = "";
        d.events.forEach(function (ev, i) {
          var li = document.createElement("li");
          li.className = i === d.events.length - 1 ? "cur" : "done";
          var b = document.createElement("strong"); b.textContent = L[ev.s] || ev.s;
          var note = ev.n === "created" ? L.created : ev.n === "edited" ? L.edited : ev.n;
          var p = document.createElement("div"); p.className = "muted";
          p.textContent = ev.w + (ev.u ? " · " + ev.u : "") + (note ? " · " + note : "");
          li.appendChild(b); li.appendChild(p);
          ul.appendChild(li);
        });
        dlg.showModal();
      });
    });
  });
  $$("[data-close]").forEach(function (b) { b.addEventListener("click", function () { b.closest("dialog").close(); }); });

  // ---- batch selection (Document to Insurance / Payment from Insurance)
  var batch = $("#batch-form");
  if (batch) {
    var boxes = $$("input[name=claim_id]", batch), all = $("#select-all"), cnt = $("#sel-count"), tot = $("#sel-total"), go = $("#batch-go");
    var upd = function () {
      var n = 0, s = 0;
      boxes.forEach(function (b) { if (b.checked) { n++; s += Number(b.dataset.amount); } });
      cnt.textContent = n; tot.textContent = money(s / 100); go.disabled = n === 0;
      if (all) all.checked = n === boxes.length && n > 0;
    };
    boxes.forEach(function (b) { b.addEventListener("change", upd); });
    if (all) all.addEventListener("change", function () { boxes.forEach(function (b) { b.checked = all.checked; }); upd(); });
    upd();
  }

  // ---- print buttons
  $$("[data-print]").forEach(function (b) { b.addEventListener("click", function () { window.print(); }); });

  // ---- charts
  function el(n, attrs, parent) {
    var e = document.createElementNS(NS, n);
    for (var k in attrs) e.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(e);
    return e;
  }
  var COLORS = { Unpaid: "var(--outstanding)", Paid: "var(--paid)", Rejected: "var(--danger)" };

  function groupedBars(host, data, L) {
    var W = 640, H = 260, m = { l: 48, r: 10, t: 10, b: 28 };
    if (!data.labels.length) { host.innerHTML = '<div class="empty">' + L.none + "</div>"; return; }
    var svg = el("svg", { viewBox: "0 0 " + W + " " + H, role: "img", "aria-label": host.dataset.title || "chart" }, host);
    var max = 0;
    data.series.forEach(function (s) { s.values.forEach(function (v) { max = Math.max(max, v); }); });
    max = niceMax(max);
    var iw = W - m.l - m.r, ih = H - m.t - m.b;
    for (var i = 0; i <= 4; i++) {
      var y = m.t + ih - ih * i / 4;
      el("line", { x1: m.l, x2: W - m.r, y1: y, y2: y, stroke: "var(--border)" }, svg);
      el("text", { x: m.l - 6, y: y + 4, "text-anchor": "end" }, svg).textContent = short(max * i / 4);
    }
    var gw = iw / data.labels.length, bw = Math.min(20, (gw - 8) / data.series.length);
    data.labels.forEach(function (lb, gi) {
      var x0 = m.l + gi * gw + (gw - bw * data.series.length) / 2;
      data.series.forEach(function (s, si) {
        var h = ih * s.values[gi] / max;
        var r = el("rect", { x: x0 + si * bw, y: m.t + ih - h, width: Math.max(bw - 2, 1), height: Math.max(h, 0), rx: 3, fill: COLORS[s.name] }, svg);
        el("title", {}, r).textContent = lb + " · " + L[s.name] + ": " + money(s.values[gi]);
      });
      var tx = el("text", { x: m.l + gi * gw + gw / 2, y: H - 8, "text-anchor": "middle" }, svg);
      tx.textContent = lb.slice(2).replace("-", "/");
    });
    legend(host, data.series.map(function (s) { return [L[s.name], COLORS[s.name]]; }));
  }
  function niceMax(v) {
    if (v <= 0) return 1;
    var p = Math.pow(10, Math.floor(Math.log10(v))), n = v / p;
    return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * p;
  }
  function legend(host, items) {
    var d = document.createElement("div"); d.className = "legend";
    items.forEach(function (it) { var s = document.createElement("span"); var i = document.createElement("i"); i.style.background = it[1]; s.appendChild(i); s.appendChild(document.createTextNode(it[0])); d.appendChild(s); });
    host.appendChild(d);
  }
  function hbars(host, rows, L) {
    if (!rows.length) { host.innerHTML = '<div class="empty">' + L.none + "</div>"; return; }
    var max = Math.max.apply(null, rows.map(function (r) { return r.value; })) || 1;
    rows.forEach(function (r) {
      var d = document.createElement("div"); d.className = "bar";
      var a = document.createElement("div"); a.className = "lbl"; a.textContent = r.label; a.title = r.label + " (" + r.count + ")";
      var t = document.createElement("div"); t.className = "track";
      var f = document.createElement("div"); f.className = "fill"; f.style.width = (100 * r.value / max) + "%"; t.appendChild(f);
      var v = document.createElement("div"); v.className = "mono"; v.textContent = money(r.value);
      d.appendChild(a); d.appendChild(t); d.appendChild(v); host.appendChild(d);
    });
  }
  function donut(host, rows, L) {
    var total = rows.reduce(function (s, r) { return s + r.value; }, 0);
    if (!total) { host.innerHTML = '<div class="empty">' + L.none + "</div>"; return; }
    var svg = el("svg", { viewBox: "0 0 200 200", style: "max-width:220px;margin:0 auto", role: "img" }, host);
    var cols = ["var(--c1)", "var(--c2)", "var(--c3)", "var(--c4)", "var(--c5)", "var(--c6)"], a0 = -Math.PI / 2, items = [];
    rows.forEach(function (r, i) {
      var a1 = a0 + 2 * Math.PI * r.value / total, big = a1 - a0 > Math.PI ? 1 : 0, R = 90, ri = 56;
      var p = function (a, rr) { return (100 + rr * Math.cos(a)).toFixed(2) + " " + (100 + rr * Math.sin(a)).toFixed(2); };
      var path = rows.length === 1 ? "M100 10 A90 90 0 1 1 99.99 10 L99.99 44 A56 56 0 1 0 100 44Z" :
        "M" + p(a0, R) + " A90 90 0 " + big + " 1 " + p(a1, R) + " L" + p(a1, ri) + " A56 56 0 " + big + " 0 " + p(a0, ri) + "Z";
      var pe = el("path", { d: path, fill: cols[i % cols.length] }, svg);
      el("title", {}, pe).textContent = r.label + ": " + money(r.value) + " (" + Math.round(100 * r.value / total) + "%)";
      items.push([r.label + " " + Math.round(100 * r.value / total) + "%", cols[i % cols.length]]); a0 = a1;
    });
    el("text", { x: 100, y: 98, "text-anchor": "middle", style: "font-size:13px;fill:var(--muted)" }, svg).textContent = L.total;
    el("text", { x: 100, y: 118, "text-anchor": "middle", class: "val", style: "font-size:15px" }, svg).textContent = short(total);
    legend(host, items);
  }
  $$("[data-chart]").forEach(function (h) {
    var data = JSON.parse(h.dataset.json), L = JSON.parse(h.dataset.labels || "{}");
    h.classList.add("chart");
    ({ grouped: groupedBars, hbars: hbars, donut: donut })[h.dataset.chart](h, data, L);
  });

  // ---- side panel: click a row to load its summary (server-rendered fragment)
  var pv = $("#preview-body");
  if (pv) {
    var seq = 0;
    document.addEventListener("click", function (e) {
      var tr = e.target.closest("tr[data-preview]");
      if (!tr || e.target.closest("a,button,input,label,select")) return;
      var mine = ++seq;
      $$("tr[data-preview].sel").forEach(function (r) { r.classList.remove("sel"); });
      tr.classList.add("sel");
      pv.classList.add("loading");
      fetch(tr.dataset.preview, { credentials: "same-origin" }).then(function (r) { if (!r.ok) throw 0; return r.text(); }).then(function (h) {
        if (mine !== seq) return;
        pv.innerHTML = h; pv.classList.remove("loading");
      }).catch(function () { if (mine === seq) pv.classList.remove("loading"); });
    });
  }

  // ---- admin shell: collapsible rail (>=1100px), drawer (<1100px)
  var rail = $("#rail");
  if (rail) {
    var root = document.documentElement;
    var wide = function () { return window.matchMedia("(min-width:1440px)").matches; };
    var desktop = function () { return window.matchMedia("(min-width:1100px)").matches; };
    var isCollapsed = function () {
      var r = root.getAttribute("data-rail");
      return r ? r === "collapsed" : !wide();
    };
    $$("[data-rail-toggle]").forEach(function (b) {
      b.addEventListener("click", function () {
        var next = isCollapsed() ? "expanded" : "collapsed";
        root.setAttribute("data-rail", next);
        try { localStorage.setItem("pccms-rail", next); } catch (e) {}
      });
    });
    var drawer = function (open) { document.body.classList.toggle("rail-open", open); };
    $$("[data-rail-open]").forEach(function (b) { b.addEventListener("click", function () { drawer(true); }); });
    $$("[data-rail-close]").forEach(function (b) { b.addEventListener("click", function () { drawer(false); }); });
    rail.addEventListener("click", function (e) { if (e.target.closest("a") && !desktop()) drawer(false); });
    // Animated tab switch: fade the page out, then follow the link (entrance is CSS-only on the next page).
    var calm = window.matchMedia("(prefers-reduced-motion:reduce)");
    rail.addEventListener("click", function (e) {
      var a = e.target.closest(".rail-nav a");
      if (!a || calm.matches || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      if (a.origin !== location.origin || a.href === location.href) return;
      e.preventDefault();
      document.body.classList.add("page-leave");
      setTimeout(function () { location.href = a.href; }, 150);
    });
    window.addEventListener("pageshow", function () { document.body.classList.remove("page-leave"); });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") drawer(false);
    });
  }
})();
