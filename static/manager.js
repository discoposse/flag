(function () {
  "use strict";
  var state = null, viewerIndex = -1, dragName = null;
  var $ = function (id) { return document.getElementById(id); };
  var sheet = $("sheet"), tpl = $("frame-tpl");

  function api(path, body) {
    var opts = { method: body === undefined ? "GET" : "POST", headers: { "X-MicFlag": "1" }, cache: "no-store" };
    if (body instanceof FormData) opts.body = body;
    else if (body !== undefined) { opts.body = JSON.stringify(body); opts.headers["Content-Type"] = "application/json"; }
    return fetch(path, opts).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) {
        if (!r.ok) throw new Error(j.error || j.description || ("Request failed (" + r.status + ")"));
        return j;
      });
    });
  }

  var toastTimer;
  function toast(msg, bad) {
    var t = $("toast");
    t.textContent = msg; t.className = "toast mono" + (bad ? " bad" : ""); t.hidden = false;
    clearTimeout(toastTimer); toastTimer = setTimeout(function () { t.hidden = true; }, bad ? 6000 : 2600);
  }
  function fail(e) { toast(e.message, true); }

  function size(b) { return b > 1048576 ? (b / 1048576).toFixed(1) + " MB" : Math.round(b / 1024) + " KB"; }
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function thumb(it) { return "/img/thumb/" + encodeURIComponent(it.name) + "?v=" + it.rev; }

  function renderTally() {
    var t = $("tally"), ss = state.slideshow;
    $("tally-name").textContent = state.on_air || "nothing on screen";
    t.classList.toggle("off", !state.on_air);
    var loopCount = state.items.filter(function (i) { return i.in_rotation; }).length;
    $("tally-mode").textContent = ss.enabled
      ? "looping " + loopCount + " · " + ss.seconds + "s each" + (state.next_change_in != null ? " · next in " + Math.ceil(state.next_change_in) + "s" : "")
      : "held";
    $("ss-on").checked = !!ss.enabled;
    if (document.activeElement !== $("ss-secs")) $("ss-secs").value = ss.seconds;
  }

  function render(s) {
    if (s) state = s;
    renderTally();
    var existing = {};
    Array.prototype.forEach.call(sheet.children, function (li) { existing[li.dataset.name] = li; });
    var frag = document.createDocumentFragment();
    state.items.forEach(function (it, i) {
      var li = existing[it.name];
      if (!li || li.dataset.rev !== String(it.rev)) { if (li) li.remove(); li = build(it); }
      delete existing[it.name];
      li.querySelector(".frame-no").textContent = pad(i + 1);
      li.querySelector(".frame-meta").textContent = size(it.bytes);
      li.querySelector(".act-loop input").checked = it.in_rotation;
      li.classList.toggle("is-live", it.name === state.on_air);
      li.classList.toggle("is-out", state.slideshow.enabled && !it.in_rotation);
      frag.appendChild(li);
    });
    sheet.appendChild(frag);
    Object.keys(existing).forEach(function (k) { existing[k].remove(); });
    $("empty").hidden = state.items.length > 0;
  }

  function build(it) {
    var li = tpl.content.firstElementChild.cloneNode(true);
    li.dataset.name = it.name; li.dataset.rev = it.rev;
    li.querySelector("img").src = thumb(it);
    li.querySelector("img").alt = it.name;
    li.querySelector(".frame-name").textContent = it.name;
    li.querySelector(".frame-name").title = it.name;
    return li;
  }

  function indexOf(name) { for (var i = 0; i < state.items.length; i++) if (state.items[i].name === name) return i; return -1; }
  function goLive(name) { return api("/api/live", { name: name }).then(function (s) { render(s); toast("On air: " + name); }); }

  sheet.addEventListener("click", function (e) {
    var li = e.target.closest(".frame"); if (!li) return;
    var name = li.dataset.name;
    if (e.target.closest(".act-live")) goLive(name).catch(fail);
    else if (e.target.closest(".act-del")) {
      if (confirm("Delete " + name + "?\nIt moves to the trash folder on discopi and can be restored from there."))
        api("/api/delete", { name: name }).then(function (s) { render(s); toast("Moved to trash: " + name); }).catch(fail);
    } else if (e.target.closest(".frame-pic")) openViewer(indexOf(name));
  });
  sheet.addEventListener("change", function (e) {
    if (!e.target.closest(".act-loop")) return;
    var name = e.target.closest(".frame").dataset.name;
    api("/api/rotation", { name: name, include: e.target.checked }).then(render).catch(fail);
  });

  // reorder: drag and drop
  function saveOrder(order) { return api("/api/order", { order: order }).then(render).catch(function (e) { fail(e); refresh(); }); }
  function clearMarks() { Array.prototype.forEach.call(sheet.querySelectorAll(".drop-before,.drop-after"), function (el) { el.classList.remove("drop-before", "drop-after"); }); }
  sheet.addEventListener("dragstart", function (e) {
    var li = e.target.closest(".frame"); if (!li) return;
    dragName = li.dataset.name; li.classList.add("dragging");
    e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", dragName);
  });
  sheet.addEventListener("dragend", function (e) { var li = e.target.closest(".frame"); if (li) li.classList.remove("dragging"); clearMarks(); dragName = null; });
  sheet.addEventListener("dragover", function (e) {
    if (!dragName) return;
    var li = e.target.closest(".frame"); if (!li || li.dataset.name === dragName) return;
    e.preventDefault(); clearMarks();
    var r = li.getBoundingClientRect();
    li.classList.add(e.clientX < r.left + r.width / 2 ? "drop-before" : "drop-after");
  });
  sheet.addEventListener("drop", function (e) {
    if (!dragName) return;
    e.preventDefault();
    var li = e.target.closest(".frame"); if (!li || li.dataset.name === dragName) return clearMarks();
    var after = li.classList.contains("drop-after");
    var order = state.items.map(function (i) { return i.name; }).filter(function (n) { return n !== dragName; });
    var at = order.indexOf(li.dataset.name) + (after ? 1 : 0);
    order.splice(at, 0, dragName);
    clearMarks(); saveOrder(order);
  });
  // reorder: keyboard
  sheet.addEventListener("keydown", function (e) {
    var li = e.target.closest(".frame"); if (!li || e.target !== li) return;
    var i = indexOf(li.dataset.name);
    if (e.altKey && (e.key === "ArrowLeft" || e.key === "ArrowRight")) {
      e.preventDefault();
      var j = i + (e.key === "ArrowLeft" ? -1 : 1);
      if (j < 0 || j >= state.items.length) return;
      var order = state.items.map(function (x) { return x.name; });
      order.splice(j, 0, order.splice(i, 1)[0]);
      saveOrder(order).then(function () { var el = sheet.querySelector('[data-name="' + CSS.escape(li.dataset.name) + '"]'); if (el) el.focus(); });
    } else if (e.key === "Enter") openViewer(i);
  });

  // slideshow
  function saveLoop() {
    api("/api/slideshow", { enabled: $("ss-on").checked, seconds: parseInt($("ss-secs").value, 10) || 30 })
      .then(function (s) { render(s); toast(s.slideshow.enabled ? "Looping every " + s.slideshow.seconds + "s" : "Loop off, holding " + s.on_air); })
      .catch(fail);
  }
  $("ss-on").addEventListener("change", saveLoop);
  $("ss-secs").addEventListener("change", function () { if ($("ss-on").checked) saveLoop(); });

  // upload
  function upload(files) {
    files = Array.prototype.filter.call(files, function (f) { return /^image\//.test(f.type) || /\.(png|jpe?g|webp|gif)$/i.test(f.name); });
    if (!files.length) return toast("Those weren't images", true);
    var fd = new FormData();
    files.forEach(function (f) { fd.append("files", f, f.name); });
    toast("Uploading " + files.length + "…");
    api("/api/upload", fd).then(function (r) {
      render(r.state);
      var msg = r.added.length ? "Added " + r.added.join(", ") : "Nothing added";
      if (r.rejected.length) msg += " · skipped " + r.rejected.map(function (x) { return x.name + " (" + x.why + ")"; }).join(", ");
      toast(msg, r.rejected.length > 0 && !r.added.length);
    }).catch(fail);
  }
  $("file-input").addEventListener("change", function (e) { upload(e.target.files); e.target.value = ""; });
  var dragDepth = 0;
  function hasFiles(e) { return e.dataTransfer && Array.prototype.indexOf.call(e.dataTransfer.types, "Files") >= 0; }
  window.addEventListener("dragenter", function (e) { if (!hasFiles(e)) return; dragDepth++; $("drop").hidden = false; });
  window.addEventListener("dragleave", function (e) { if (!hasFiles(e)) return; if (--dragDepth <= 0) { dragDepth = 0; $("drop").hidden = true; } });
  window.addEventListener("dragover", function (e) { if (hasFiles(e)) e.preventDefault(); });
  window.addEventListener("drop", function (e) {
    if (!hasFiles(e)) return;
    e.preventDefault(); dragDepth = 0; $("drop").hidden = true; upload(e.dataTransfer.files);
  });

  // viewer
  function openViewer(i) {
    if (i < 0) return;
    viewerIndex = i;
    var it = state.items[i];
    $("viewer-img").src = "/img/screen/" + encodeURIComponent(it.name) + "?v=" + it.rev;
    $("viewer-name").textContent = pad(i + 1) + "  " + it.name + (it.name === state.on_air ? "  · on air" : "");
    $("viewer-live").hidden = it.name === state.on_air;
    $("viewer").hidden = false;
    $("viewer-close").focus();
  }
  function closeViewer() { $("viewer").hidden = true; viewerIndex = -1; }
  $("viewer-close").addEventListener("click", closeViewer);
  $("viewer-live").addEventListener("click", function () {
    var it = state.items[viewerIndex];
    goLive(it.name).then(function () { openViewer(indexOf(it.name)); }).catch(fail);
  });
  $("viewer").addEventListener("click", function (e) { if (e.target === $("viewer")) closeViewer(); });
  document.addEventListener("keydown", function (e) {
    if ($("viewer").hidden) return;
    if (e.key === "Escape") closeViewer();
    else if (e.key === "ArrowRight") openViewer((viewerIndex + 1) % state.items.length);
    else if (e.key === "ArrowLeft") openViewer((viewerIndex - 1 + state.items.length) % state.items.length);
  });

  function refresh() { return api("/api/state").then(render).catch(function () {}); }
  refresh();
  setInterval(function () { if (!dragName && document.visibilityState === "visible") refresh(); }, 4000);
})();
