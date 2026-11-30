// pfa: keyboard review, budget helpers and chart tooltips. No dependencies.
(function () {
  "use strict";

  // ---- review queue: keyboard approval -----------------------------------
  var sel = 0;
  function rows() { return Array.prototype.slice.call(document.querySelectorAll("tr.q")); }
  function select(i, scroll) {
    var all = rows();
    if (!all.length) return;
    sel = Math.max(0, Math.min(i, all.length - 1));
    all.forEach(function (r, n) { r.classList.toggle("sel", n === sel); });
    if (scroll) all[sel].scrollIntoView({ block: "nearest" });
  }
  function typing(el) { return el && /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName); }

  document.addEventListener("keydown", function (e) {
    if (document.body.dataset.page !== "review" || e.metaKey || e.ctrlKey || e.altKey) return;
    var active = document.activeElement;
    if (typing(active)) {
      if (e.key === "Escape") active.blur();
      return; // Enter inside a field submits its form the normal way
    }
    var all = rows();
    if (!all.length) return;
    var row = all[sel];
    switch (e.key) {
      case "j": case "ArrowDown": select(sel + 1, true); break;
      case "k": case "ArrowUp": select(sel - 1, true); break;
      case "c": { var c = row.querySelector("input.cat"); c.focus(); c.select(); break; }
      case "Enter": {
        var cat = row.querySelector("input.cat");
        if (!cat.value.trim()) { cat.focus(); break; }
        row.querySelector("button.approve").click();
        break;
      }
      case "t": { var p = row.querySelector("button.pair"); if (p) p.click(); break; }
      case "x": { var d = row.querySelector("button.dismiss"); if (d) d.click(); break; }
      default: return;
    }
    e.preventDefault();
  });
  document.addEventListener("click", function (e) {
    var row = e.target.closest && e.target.closest("tr.q");
    if (row) select(rows().indexOf(row), false);
  });
  document.addEventListener("focusin", function (e) {
    var row = e.target.closest && e.target.closest("tr.q");
    if (row) select(rows().indexOf(row), false);
  });
  // After the queue is redrawn, stay on the same position: the next row moves up.
  document.addEventListener("htmx:afterSwap", function () { select(sel, false); });
  document.addEventListener("DOMContentLoaded", function () { select(0, false); });

  // ---- budget: Enter and the arrow keys walk down the Assigned column ------------
  document.addEventListener("keydown", function (e) {
    var el = e.target;
    if (!el.matches || !el.matches("table.budget input.amt")) return;
    var step = e.key === "Enter" || e.key === "ArrowDown" ? 1 : e.key === "ArrowUp" ? -1 : 0;
    if (!step) return;
    var all = Array.prototype.slice.call(document.querySelectorAll("table.budget input.amt"));
    var next = all[all.indexOf(el) + step];
    e.preventDefault();
    if (next) { next.focus(); next.select(); } else { el.blur(); } // leaving the field saves it
  });

  // ---- budget: "Cover" fills the move form ------------------------------------
  document.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest("button.cover");
    if (!b) return;
    var form = document.getElementById("move");
    form.elements.amount.value = b.dataset.amount;
    form.elements.dst.value = b.dataset.env;
    form.elements.src.focus();
    form.scrollIntoView({ block: "nearest" });
  });

  // ---- side panel: help for the screen you are on -------------------------------------
  // The panel sits beside the page, not over it, so the words can be read next to
  // the thing they describe. It stays open from one screen to the next until closed.
  var side = null, sideBody = null, opener = null;
  function remember(kind) {
    try {
      if (kind) sessionStorage.setItem("pfa-side", kind); else sessionStorage.removeItem("pfa-side");
    } catch (err) { /* private browsing: the panel just does not persist */ }
  }
  function remembered() { try { return sessionStorage.getItem("pfa-side"); } catch (err) { return null; } }
  function sideOpen() { return side && !side.hidden; }
  function closeSide(refocus) {
    if (!sideOpen()) return;
    side.hidden = true;
    document.body.classList.remove("with-side");
    remember(null);
    if (opener) { opener.setAttribute("aria-expanded", "false"); if (refocus) opener.focus(); }
    opener = null;
  }
  function openSide(link, kind, focus) {
    side = side || document.getElementById("side");
    sideBody = sideBody || document.getElementById("side-body");
    if (!side || !window.htmx) { window.location.href = link.href; return; }
    var url = link.getAttribute("data-side-url");
    window.htmx.ajax("GET", url, { target: "#side-body", swap: "innerHTML" }).then(function () {
      var first = sideBody.firstElementChild;
      if (!first) { window.location.href = link.href; return; } // the panel could not load: open the page
      document.getElementById("side-title").textContent = first.getAttribute("data-side-title") || "";
      if (opener && opener !== link) opener.setAttribute("aria-expanded", "false");
      opener = link;
      link.setAttribute("aria-expanded", "true");
      side.dataset.kind = kind;
      side.hidden = false;
      side.scrollTop = 0;
      document.body.classList.add("with-side");
      remember(kind);
      if (focus) side.focus();
    });
  }
  function toggleSide(link, kind) {
    if (sideOpen() && side.dataset.kind === kind) closeSide(true); else openSide(link, kind, true);
  }
  document.addEventListener("click", function (e) {
    if (e.metaKey || e.ctrlKey || e.shiftKey || !e.target.closest) return; // let a new tab open
    var link = e.target.closest("a[data-side-url]");
    if (link) { e.preventDefault(); toggleSide(link, link.getAttribute("data-side")); return; }
    if (e.target.closest("[data-side-close]")) closeSide(true);
  });
  document.addEventListener("keydown", function (e) {
    if (e.metaKey || e.ctrlKey || e.altKey || typing(document.activeElement)) return;
    if (e.key === "?") {
      var link = document.querySelector('a[data-side="help"]');
      if (link) { e.preventDefault(); toggleSide(link, "help"); }
    } else if (e.key === "Escape" && sideOpen()) {
      closeSide(true);
    }
  });
  document.addEventListener("DOMContentLoaded", function () {
    var kind = remembered();
    var link = kind && /^[a-z]+$/.test(kind) && document.querySelector('a[data-side="' + kind + '"]');
    if (link) openSide(link, kind, false);
  });

  // ---- chart tooltips ---------------------------------------------------------------
  // Each hit area carries its own data. Text is set with textContent, never as HTML.
  var tip;
  function show(target, x, y) {
    tip = tip || document.getElementById("tip");
    var data;
    try { data = JSON.parse(target.getAttribute("data-tip")); } catch (err) { return; }
    tip.textContent = "";
    var title = document.createElement("div");
    title.className = "t";
    title.textContent = data.title;
    tip.appendChild(title);
    data.rows.forEach(function (r) {
      var line = document.createElement("div"); line.className = "r";
      var name = document.createElement("span"); name.className = "n";
      if (r[2]) { var key = document.createElement("span"); key.className = "k"; key.style.background = r[2]; name.appendChild(key); }
      name.appendChild(document.createTextNode(r[0]));
      var value = document.createElement("span"); value.className = "v"; value.textContent = r[1];
      line.appendChild(name); line.appendChild(value); tip.appendChild(line);
    });
    tip.hidden = false;
    var box = tip.getBoundingClientRect();
    var left = x + 14, top = y + 14;
    if (left + box.width > window.innerWidth - 8) left = x - box.width - 14;
    if (top + box.height > window.innerHeight - 8) top = y - box.height - 14;
    tip.style.left = Math.max(8, left) + "px";
    tip.style.top = Math.max(8, top) + "px";
    var cross = target.parentNode.querySelector(".crosshair");
    if (cross && target.dataset.x) {
      cross.setAttribute("x1", target.dataset.x); cross.setAttribute("x2", target.dataset.x);
      cross.setAttribute("visibility", "visible");
    }
  }
  function hide(target) {
    if (tip) tip.hidden = true;
    var cross = target && target.parentNode && target.parentNode.querySelector(".crosshair");
    if (cross) cross.setAttribute("visibility", "hidden");
  }
  function hit(e) { return e.target.closest && e.target.closest(".hit[data-tip]"); }
  document.addEventListener("pointermove", function (e) { var h = hit(e); if (h) show(h, e.clientX, e.clientY); });
  document.addEventListener("pointerout", function (e) { var h = hit(e); if (h) hide(h); });
  document.addEventListener("focusin", function (e) {
    var h = hit(e);
    if (h) { var b = h.getBoundingClientRect(); show(h, b.left + b.width / 2, b.top + 20); }
  });
  document.addEventListener("focusout", function (e) { var h = hit(e); if (h) hide(h); });
})();
