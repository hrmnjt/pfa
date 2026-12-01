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
      if (kind === "feedback") readyFeedback(focus); else if (focus) side.focus();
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
    if (picking && e.key === "Escape") { e.preventDefault(); stopPick(); return; }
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

  // ---- feedback: notes about the app, taken on the screen they are about ----------------
  var DRAFT = "pfa-feedback-draft";
  function draft(value) {
    try {
      if (value === undefined) return sessionStorage.getItem(DRAFT) || "";
      if (value) sessionStorage.setItem(DRAFT, value); else sessionStorage.removeItem(DRAFT);
    } catch (err) { /* no storage: the draft just does not survive a page change */ }
    return "";
  }
  function feedbackForm() { return document.getElementById("feedback-form"); }
  function readyFeedback(focus) {
    var form = feedbackForm();
    if (!form) return;
    var root = form.closest(".feedback");
    if (root && root.hasAttribute("data-saved")) { draft(""); root.removeAttribute("data-saved"); }
    var text = form.elements.text;
    if (!text.value) text.value = draft();
    if (focus) text.focus();
  }
  document.addEventListener("input", function (e) {
    if (e.target.id === "feedback-text") draft(e.target.value);
  });
  // The note says where it was taken. Filled in at the last moment so it is never stale.
  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (form.id !== "feedback-form") return;
    form.elements.page.value = window.location.pathname + window.location.search;
    form.elements.screen.value = document.body.dataset.page || "";
    form.elements.viewport.value = window.innerWidth + "x" + window.innerHeight;
    form.elements.theme.value = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }, true);
  document.addEventListener("htmx:afterSwap", function () { readyFeedback(false); });

  // Copy every note, as text, for pasting somewhere else.
  document.addEventListener("click", function (e) {
    var button = e.target.closest && e.target.closest("button[data-copy]");
    if (!button) return;
    var source = document.querySelector(button.getAttribute("data-copy"));
    if (!source) return;
    var original = button.dataset.label || (button.dataset.label = button.textContent);
    function done(text) {
      button.textContent = text;
      window.setTimeout(function () { button.textContent = original; }, 2500);
    }
    function byHand() { // no clipboard access: show the text, selected, ready for Cmd+C
      var box = source.closest("details");
      if (box) box.open = true;
      source.focus(); source.select();
      done("Selected. Press Cmd+C");
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(source.value).then(function () { done("Copied. Paste it where it is going"); }, byHand);
    } else {
      byHand();
    }
  });

  // "Point at it": the next click on the page names the element the note is about.
  // Only its place in the page and, for controls and headings, its caption are
  // taken. The contents of table cells and fields are never read.
  var picking = false, pickBox = null, pickBar = null;
  function ownText(el) {
    for (var n = el.firstChild; n; n = n.nextSibling) {
      if (n.nodeType === 3 && n.nodeValue.trim()) return n.nodeValue.trim();
    }
    return el.textContent.replace(/\s+/g, " ").trim();
  }
  function part(el) {
    var s = el.tagName.toLowerCase();
    if (el.id) s += "#" + el.id;
    var classes = (el.getAttribute("class") || "").split(/\s+/).filter(function (c) {
      return c && c !== "sel" && c.indexOf("htmx") !== 0;
    }).slice(0, 3);
    if (classes.length) s += "." + classes.join(".");
    var name = el.getAttribute("name");
    if (name) s += "[name=" + name + "]";
    if (/^(TD|TH)$/.test(el.tagName)) s += ":nth-child(" + (el.cellIndex + 1) + ")";
    return s;
  }
  function describe(el) {
    var parts = [], node = el;
    while (node && node !== document.body && node.tagName !== "MAIN" && parts.length < 5) {
      parts.unshift(part(node));
      if (node.id) break; // an id is enough to find it again
      node = node.parentElement;
    }
    var section = "";
    var card = el.closest("section, .hero, header.top, .budget-head, .filters, .banner");
    if (card) {
      var heading = card.querySelector("h2, .label");
      section = card.matches("header.top") ? "Top bar" : heading ? ownText(heading) : "";
    }
    var caption = el.closest("button, a, summary, h2, h3, thead th, .status, kbd");
    return {
      target: parts.join(" > "),
      section: section.slice(0, 80),
      label: caption ? caption.textContent.replace(/\s+/g, " ").trim().slice(0, 60) : ""
    };
  }
  function pickable(el) {
    if (!el || !el.closest || el.closest("#side, .pick-bar")) return null;
    el = el.closest("button, a, summary, svg") || el;
    return el === document.body || el === document.documentElement || el.tagName === "MAIN" ? null : el;
  }
  function setTarget(found) {
    var form = feedbackForm();
    if (!form) return;
    form.elements.target.value = found ? found.target : "";
    form.elements.label.value = found ? found.label : "";
    form.elements.section.value = found ? found.section : "";
    var shown = form.querySelector("[data-picked]"), hint = form.querySelector("[data-pick-hint]");
    shown.hidden = !found;
    hint.hidden = !!found;
    if (found) {
      var last = found.target.split(" > ").pop();
      form.querySelector("[data-picked-text]").textContent =
        (found.label ? "\u201c" + found.label + "\u201d" : last) + (found.section ? " in " + found.section : "");
    }
  }
  function startPick() {
    picking = true;
    document.body.classList.add("picking");
    pickBox = document.createElement("div"); pickBox.className = "pick-box"; pickBox.hidden = true;
    pickBar = document.createElement("div"); pickBar.className = "pick-bar"; pickBar.setAttribute("role", "status");
    pickBar.textContent = "Click the part of the page your note is about. Esc cancels.";
    document.body.appendChild(pickBox); document.body.appendChild(pickBar);
  }
  function stopPick() {
    picking = false;
    document.body.classList.remove("picking");
    if (pickBox) pickBox.remove();
    if (pickBar) pickBar.remove();
    pickBox = pickBar = null;
    var form = feedbackForm();
    if (form) form.elements.text.focus();
  }
  document.addEventListener("pointermove", function (e) {
    if (!picking) return;
    var el = pickable(e.target);
    pickBox.hidden = !el;
    if (!el) return;
    var r = el.getBoundingClientRect();
    pickBox.style.left = r.left + "px"; pickBox.style.top = r.top + "px";
    pickBox.style.width = r.width + "px"; pickBox.style.height = r.height + "px";
  });
  // Capture phase: while pointing, a click chooses an element and does nothing else.
  document.addEventListener("click", function (e) {
    if (picking) {
      e.preventDefault(); e.stopPropagation();
      var el = pickable(e.target);
      if (el) setTarget(describe(el));
      stopPick();
      return;
    }
    if (!e.target.closest) return;
    if (e.target.closest("[data-pick]")) { e.preventDefault(); e.stopPropagation(); startPick(); }
    else if (e.target.closest("[data-pick-clear]")) setTarget(null);
  }, true);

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
