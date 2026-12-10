/* PNC Organizer page script: quick-add preview, Quick Find (Ctrl+K), keyboard shortcuts, bulk selection,
   board drag and drop and manual reordering. Everything also works without it through plain forms. */
(function () {
  "use strict";
  var csrf = (document.querySelector('meta[name="csrf"]') || {}).content || "";

  function $(sel, root) { return (root || document).querySelector(sel); }
  function $all(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }
  function post(url, data) {
    return fetch(url, { method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF": csrf }, body: JSON.stringify(data) })
      .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.error || r.status); return j; }); });
  }
  function el(tag, attrs, text) {
    var e = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) { e.setAttribute(k, attrs[k]); });
    if (text != null) e.textContent = text;
    return e;
  }
  function toast(text, undoId) {
    var old = $(".toast"); if (old) old.remove();
    var t = el("div", { "class": "toast" }, text);
    if (undoId) {
      var f = el("form", { method: "post", action: "/undo/" + undoId, "class": "inline" });
      f.appendChild(el("input", { type: "hidden", name: "csrf", value: csrf }));
      f.appendChild(el("input", { type: "hidden", name: "back", value: location.pathname + location.search }));
      var b = el("button", { "class": "btn small", id: "undobtn" }, "↩️ Undo"); f.appendChild(b); t.appendChild(f);
    }
    document.body.appendChild(t);
    setTimeout(function () { t.remove(); }, 8000);
  }

  // ---------------------------------------------------------------- quick add preview
  var quick = $("#quicktext"), parsed = $("#parsed"), timer = null;
  if (quick && parsed) {
    quick.addEventListener("input", function () {
      clearTimeout(timer);
      var text = quick.value;
      if (!text.trim()) { parsed.hidden = true; return; }
      timer = setTimeout(function () {
        fetch("/api/parse?text=" + encodeURIComponent(text), { credentials: "same-origin" })
          .then(function (r) { return r.json(); })
          .then(function (j) {
            parsed.textContent = "";
            parsed.appendChild(el("b", {}, j.title || "(no title yet)"));
            (j.parts || []).forEach(function (p) { parsed.appendChild(el("span", { "class": "chip" }, p[0] + ": " + p[1])); });
            (j.unknown || []).forEach(function (u) { parsed.appendChild(el("span", { "class": "chip bad" }, "unknown " + u[0] + " " + u[1])); });
            parsed.hidden = false;
          }).catch(function () { parsed.hidden = true; });
      }, 200);
    });
    quick.addEventListener("blur", function () { setTimeout(function () { parsed.hidden = true; }, 200); });
  }

  // ---------------------------------------------------------------- Quick Find
  var palette = $("#palette"), findText = $("#findtext"), findList = $("#findlist"), results = [], sel = 0, ftimer;
  function openFind() {
    if (!palette) return;
    palette.hidden = false; findText.value = ""; search(""); findText.focus();
  }
  function closeFind() { if (palette) palette.hidden = true; }
  function draw() {
    findList.textContent = "";
    results.forEach(function (r, i) {
      var li = el("li", { "class": i === sel ? "on" : "" });
      li.appendChild(el("small", {}, r.kind)); li.appendChild(document.createTextNode(" " + r.label));
      li.addEventListener("mousedown", function () { location.href = r.url; });
      findList.appendChild(li);
    });
  }
  function search(q) {
    fetch("/api/find?q=" + encodeURIComponent(q), { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(function (j) { results = j.results || []; sel = 0; draw(); });
  }
  if (palette) {
    findText.addEventListener("input", function () {
      clearTimeout(ftimer); ftimer = setTimeout(function () { search(findText.value); }, 150);
    });
    findText.addEventListener("keydown", function (e) {
      if (e.key === "ArrowDown") { sel = Math.min(sel + 1, results.length - 1); draw(); e.preventDefault(); }
      else if (e.key === "ArrowUp") { sel = Math.max(sel - 1, 0); draw(); e.preventDefault(); }
      else if (e.key === "Enter" && results[sel]) { location.href = results[sel].url; }
      else if (e.key === "Escape") { closeFind(); }
    });
    palette.addEventListener("mousedown", function (e) { if (e.target === palette) closeFind(); });
    var fb = $("#findbtn"); if (fb) fb.addEventListener("click", function (e) { e.preventDefault(); openFind(); });
  }

  // ---------------------------------------------------------------- shortcuts
  var pendingG = false;
  document.addEventListener("keydown", function (e) {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openFind(); return; }
    var t = e.target, tag = (t.tagName || "").toLowerCase();
    if (tag === "input" || tag === "textarea" || tag === "select" || t.isContentEditable || e.ctrlKey || e.metaKey || e.altKey) return;
    if (pendingG) {
      pendingG = false;
      var go = { t: "/tasks?view=today", u: "/upcoming", b: "/board", m: "/matrix", f: "/filters", c: "/calendar", a: "/activity" }[e.key];
      if (go) { location.href = go; e.preventDefault(); }
      return;
    }
    if (e.key === "g") { pendingG = true; setTimeout(function () { pendingG = false; }, 1200); return; }
    if (e.key === "q" && quick) { quick.focus(); e.preventDefault(); }
    else if (e.key === "/") {
      e.preventDefault();
      var box = $("#searchbox");
      if (box) { var d = box.closest("details"); if (d) d.open = true; box.focus(); } else { location.href = "/tasks?view=all#search"; }
    } else if (e.key === "e") {
      var card = $("[data-completable]");
      if (card) {
        var f = $all('form[action$="/status"]', card).filter(function (x) { return x.status && x.status.value === "5"; })[0];
        if (f) f.submit();
      }
    } else if (e.key === "z") { var u = $("#undobtn"); if (u) u.click(); }
    else if (e.key === "Escape") { closeFind(); }
  });
  if (location.hash === "#search") { var sb = $("#searchbox"); if (sb) { sb.closest("details").open = true; sb.focus(); } }

  // ---------------------------------------------------------------- bulk selection
  var bulk = $("#bulkform");
  if (bulk) {
    var count = $("#bulkcount");
    var update = function () {
      var n = $all("input.pick:checked").length;
      count.textContent = n ? n + " ticked" : "Tick tasks";
      bulk.classList.toggle("active", n > 0);
    };
    document.addEventListener("change", function (e) { if (e.target.classList && e.target.classList.contains("pick")) update(); });
    var all = $("#pickall");
    if (all) all.addEventListener("change", function () { $all("input.pick").forEach(function (c) { c.checked = all.checked; }); update(); });
    bulk.addEventListener("submit", function (e) {
      if (bulk.action.value === "delete" && !confirm("Delete the ticked tasks and their subtasks? You can undo each with /undo for 30 days.")) e.preventDefault();
    });
    update();
  }

  // ---------------------------------------------------------------- drag helpers
  function afterElement(container, y, selector) {
    var items = $all(selector + ":not(.dragging)", container), best = null, bestOffset = -Infinity;
    items.forEach(function (child) {
      var box = child.getBoundingClientRect(), offset = y - box.top - box.height / 2;
      if (offset < 0 && offset > bestOffset) { bestOffset = offset; best = child; }
    });
    return best;
  }
  function ids(list, selector) { return $all(selector, list).map(function (x) { return x.dataset.id; }); }

  // ---------------------------------------------------------------- board
  var board = $("#board");
  if (board) {
    var dragged = null, from = null;
    board.addEventListener("dragstart", function (e) {
      var card = e.target.closest && e.target.closest(".card-t"); if (!card) return;
      dragged = card; from = card.parentNode; card.classList.add("dragging");
      e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", card.dataset.id);
    });
    board.addEventListener("dragend", function () { if (dragged) dragged.classList.remove("dragging"); });
    $all(".col", board).forEach(function (col) {
      var list = $(".cards", col);
      col.addEventListener("dragover", function (e) {
        if (!dragged) return; e.preventDefault(); col.classList.add("over");
        var after = afterElement(list, e.clientY, ".card-t");
        if (after) list.insertBefore(dragged, after); else list.appendChild(dragged);
      });
      col.addEventListener("dragleave", function () { col.classList.remove("over"); });
      col.addEventListener("drop", function (e) {
        e.preventDefault(); col.classList.remove("over");
        if (!dragged) return;
        var card = dragged, oldList = from; dragged = null;
        card.classList.remove("dragging");
        post("/api/move", { id: card.dataset.id, status: col.dataset.status, order: ids(list, ".card-t") })
          .then(function (j) {
            counts();
            if (oldList !== list) toast("#" + card.dataset.id + " moved to " + $("h2", col).firstChild.textContent.trim() +
              (j.spawned && j.spawned.length ? " · next occurrence #" + j.spawned[0] : ""), j.undo);
          })
          .catch(function (err) { oldList.appendChild(card); counts(); toast("❗ " + err.message); });
      });
    });
    var counts = function () { $all(".col", board).forEach(function (c) { $("h2 small", c).textContent = $all(".card-t", c).length; }); };
  }

  // ---------------------------------------------------------------- manual order in lists
  $all("ul.sortable").forEach(function (list) {
    var item = null;
    list.addEventListener("dragstart", function (e) {
      item = e.target.closest && e.target.closest("li.task"); if (!item) return;
      item.classList.add("dragging"); e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", item.dataset.id);
    });
    list.addEventListener("dragover", function (e) {
      if (!item) return; e.preventDefault();
      var after = afterElement(list, e.clientY, "li.task");
      if (after) list.insertBefore(item, after); else list.appendChild(item);
    });
    list.addEventListener("dragend", function () {
      if (!item) return; item.classList.remove("dragging"); item = null;
      post("/api/reorder", { order: ids(list, "li.task") }).catch(function (err) { toast("❗ " + err.message); });
    });
  });

  // ---------------------------------------------------------------- feature lists follow the project
  $all("form").forEach(function (f) {
    var project = f.querySelector('select[name="project"]'), feature = f.querySelector('select[name="feature"]');
    if (!project || !feature || feature.id === "feature") return;
    var only = function () {
      var p = project.value.toLowerCase();
      Array.prototype.forEach.call(feature.options, function (o) {
        var show = !o.dataset.project || !p || o.dataset.project.toLowerCase() === p;
        o.hidden = !show; if (!show && o.selected) feature.value = "";
      });
    };
    project.addEventListener("change", only); only();
  });
})();
