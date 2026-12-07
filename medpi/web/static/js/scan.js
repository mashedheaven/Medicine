// MedPi scan flow: photo → (downscale in the browser) → /api/v1/scans → suggestions.
// Confirm-first: dates read from photos are offered as chips and the person taps (or types)
// the right one; Save stays disabled until the expiry is confirmed or "No date" is chosen.
// Uses <input type="file" capture>, which works over plain http:// on the LAN.
(function () {
  "use strict";
  var scanner = document.getElementById("scanner");
  var form = document.getElementById("item-form");
  if (!scanner || !form) return;

  var $ = function (id) { return document.getElementById(id); };
  var shots = $("shots");
  var statusEl = $("scan-status");
  var photoInputs = $("photo-inputs");
  var ocrBox = $("ocr-text");
  var ocrList = $("ocr-lines");
  var chipsBox = $("expiry-chips");
  var confirmNote = $("confirm-note");
  var sourceInput = $("expiry_source");
  var confirmedInput = $("expiry_confirmed");
  var monthInput = $("f-expiry_month");
  var dayInput = $("f-expiry_day");
  var requireConfirm = form.hasAttribute("data-require-confirm");
  var vlmEnabled = scanner.getAttribute("data-vlm") === "1";
  var MAX_SIDE = 2400;
  var FIELDS = {
    name: "f-name", strength: "f-strength", form: "f-form", active_ingredient: "f-active_ingredient",
    brand: "f-brand", batch: "f-batch_number", quantity: "f-quantity_total", unit: "f-unit"
  };
  var SOURCE_TEXT = { gs1: "2D barcode", ocr: "photo", region: "selected area", computed: "MFG + shelf life", vlm: "Mac model", manual: "typed" };
  var best = {};      // field -> confidence of the value currently shown
  var dirty = {};     // fields edited by hand: never overwrite those
  var choices = [];   // expiry candidates from every scan
  var pending = 0;
  var allLines = [];
  var lastScan = null; // {id, url}

  // ---------------------------------------------------------------- helpers
  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function icon(name) {
    var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", "i");
    var use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", "#" + name);
    svg.appendChild(use);
    return svg;
  }
  function setStatus(text, kind) {
    statusEl.textContent = "";
    statusEl.classList.toggle("is-error", kind === "error");
    if (kind === "busy") statusEl.appendChild(el("span", "spinner"));
    else statusEl.appendChild(icon(kind === "error" ? "i-alert" : kind === "ok" ? "i-check" : "i-spark"));
    statusEl.appendChild(el("span", "", text));
  }
  function formatNumber(v) {
    var n = Number(v);
    return isFinite(n) ? String(Math.round(n * 100) / 100) : String(v);
  }
  function confidenceWord(score) {
    return score >= 0.85 ? "high confidence" : score >= 0.5 ? "medium confidence" : "low confidence";
  }
  function addHidden(name, value) {
    var input = el("input");
    input.type = "hidden";
    input.name = name;
    input.value = value;
    photoInputs.appendChild(input);
  }
  function postJSON(url, body) {
    var opts = { method: "POST", credentials: "same-origin" };
    if (body) { opts.headers = { "Content-Type": "application/json" }; opts.body = JSON.stringify(body); }
    return fetch(url, opts).then(function (resp) {
      return resp.json().catch(function () { return {}; }).then(function (data) {
        if (!resp.ok) throw new Error(data.detail || ("Request failed (" + resp.status + ")"));
        return data;
      });
    });
  }

  // ---------------------------------------------------------------- confirmation state
  function isConfirmed() { return confirmedInput && confirmedInput.value === "1"; }
  function currentExpiryLabel() {
    var checked = form.querySelector("input[name=expiry_precision]:checked");
    var precision = checked ? checked.value : "month";
    var value = precision === "day" ? dayInput.value : monthInput.value;
    var hit = choices.filter(function (c) { return matches(c); })[0];
    return hit ? hit.label : value;
  }
  function updateGate() {
    var blocked = (requireConfirm && !isConfirmed()) || pending > 0;
    form.querySelectorAll("button[type=submit]").forEach(function (b) { b.disabled = blocked; });
    if (!confirmNote) return;
    confirmNote.classList.toggle("is-ok", isConfirmed());
    if (isConfirmed()) {
      confirmNote.textContent = sourceInput.value === "unknown"
        ? "Saving without an expiry date — MedPi will remind you to check it."
        : "Confirmed: " + currentExpiryLabel() + " (" + (SOURCE_TEXT[sourceInput.value] || "typed") + ").";
    } else {
      confirmNote.textContent = choices.length
        ? "Tap the correct date above to confirm it — or type it."
        : "Take a photo, or type the date — then confirm it.";
    }
  }
  function confirmExpiry(source) {
    confirmedInput.value = "1";
    sourceInput.value = source;
    var hint = form.querySelector('.ai-hint[data-hint="expiry"]');
    if (hint && hint.textContent) {
      hint.className = "ai-hint hint-high";
      hint.textContent = source === "unknown" ? "no date" : "confirmed";
    }
    renderChips();
    updateGate();
  }
  function storedSource(source) {
    return source === "region" ? "ocr" : source;
  }

  // Remember what the person typed so OCR never overwrites it; typing a date confirms it.
  form.addEventListener("input", function (event) {
    if (!event.isTrusted) return;
    var t = event.target;
    if (t === monthInput || t === dayInput) {
      dirty.expiry = true;
      if (t.value) confirmExpiry("manual"); else { confirmedInput.value = ""; updateGate(); }
    } else if (t.id) {
      dirty[t.id] = true;
    }
    if (t.classList) t.classList.remove("ai-filled");
  });
  form.addEventListener("change", function (event) {
    if (event.isTrusted && event.target.name === "expiry_precision" && (monthInput.value || dayInput.value)) {
      dirty.expiry = true;
      confirmExpiry("manual");
    }
    if (event.isTrusted && event.target.id) dirty[event.target.id] = true;
  });
  var noDate = $("no-date");
  if (noDate) {
    noDate.addEventListener("click", function () {
      monthInput.value = "";
      dayInput.value = "";
      dirty.expiry = true;
      confirmExpiry("unknown");
    });
  }

  // ---------------------------------------------------------------- expiry chips
  function applyExpiry(iso, precision) {
    var radio = form.querySelector('input[name=expiry_precision][value="' + precision + '"]');
    if (radio) radio.checked = true;
    monthInput.value = iso.slice(0, 7);
    dayInput.value = precision === "day" ? iso : "";
    var box = monthInput.closest("[data-expiry]");
    if (box && window.MedPi && window.MedPi.syncExpiry) window.MedPi.syncExpiry(box);
  }
  function matches(c) {
    var checked = form.querySelector("input[name=expiry_precision]:checked");
    var precision = checked ? checked.value : "month";
    if (c.precision !== precision) return false;
    return precision === "day" ? dayInput.value === c.date : monthInput.value === c.date.slice(0, 7);
  }
  function mergeChoices(list, sourceOverride) {
    (list || []).forEach(function (raw) {
      var c = Object.assign({}, raw);
      if (sourceOverride && c.source === "ocr") c.source = sourceOverride;
      var existing = choices.filter(function (o) { return o.date === c.date && o.precision === c.precision; })[0];
      if (!existing) choices.push(c);
      else if (c.score > existing.score || c.source === "gs1") Object.assign(existing, c);
    });
    choices.sort(function (a, b) {
      return (b.source === "gs1") - (a.source === "gs1") || b.score - a.score;
    });
    renderChips();
  }
  function renderChips() {
    if (!chipsBox) return;
    chipsBox.textContent = "";
    choices.slice(0, 4).forEach(function (c) {
      var chip = el("button", "expiry-chip");
      chip.type = "button";
      chip.appendChild(el("span", "expiry-chip-date", c.label));
      var meta = (SOURCE_TEXT[c.source] || c.source) + " · " + (c.source === "gs1" ? "exact" : confidenceWord(c.score));
      if (c.alternate) meta += " · other day/month reading";
      chip.appendChild(el("span", "expiry-chip-meta", meta));
      if (c.notes && c.notes.length) chip.title = c.notes.join(" · ");
      if (matches(c)) chip.classList.add(isConfirmed() ? "is-confirmed" : "is-preselected");
      chip.addEventListener("click", function () {
        applyExpiry(c.date, c.precision);
        dirty.expiry = true;
        confirmExpiry(storedSource(c.source));
      });
      chipsBox.appendChild(chip);
    });
  }
  function offerExpiry(expiry, sourceOverride) {
    if (!expiry || !expiry.choices) return;
    mergeChoices(expiry.choices, sourceOverride);
    var top = choices[0];
    if (top && expiry.tier === "confident" && !dirty.expiry && !isConfirmed()) {
      applyExpiry(top.date, top.precision);  // preselected; still one tap to confirm
      renderChips();
    }
    var hint = form.querySelector('.ai-hint[data-hint="expiry"]');
    if (hint) {
      var level = expiry.tier === "confident" ? "high" : expiry.tier === "choose" ? "med" : "low";
      hint.className = "ai-hint hint-" + level;
      hint.textContent = expiry.tier === "confident" ? "tap to confirm" : expiry.tier === "choose" ? "pick the right one" : "please check";
    }
    updateGate();
  }

  // ---------------------------------------------------------------- other fields
  function setHint(key, g) {
    var hint = form.querySelector('.ai-hint[data-hint="' + key + '"]');
    if (!hint) return;
    var c = g.confidence || 0;
    var level = c >= 0.75 ? "high" : c >= 0.5 ? "med" : "low";
    var source = { barcode: "from barcode", known: "matches your cabinet", reference: "from product list" }[g.source] || "read from photo";
    hint.className = "ai-hint hint-" + level;
    hint.textContent = source + (level === "low" ? " · please check" : "");
    hint.title = "Confidence " + Math.round(c * 100) + "%" + (g.raw ? " — saw “" + g.raw + "”" : "");
  }
  function setAlternatives(key, labels, input) {
    var box = form.querySelector('.alts[data-alts="' + key + '"]');
    if (!box) return;
    box.textContent = "";
    if (!labels.length) return;
    box.appendChild(el("span", "", "Or:"));
    labels.forEach(function (label) {
      var chip = el("button", "chip chip-alt", label);
      chip.type = "button";
      chip.addEventListener("click", function () {
        input.value = label;
        dirty[input.id] = true;
        box.textContent = "";
      });
      box.appendChild(chip);
    });
  }
  function fillField(key, g) {
    var input = $(FIELDS[key]);
    if (!input || dirty[input.id] || g.value === null || g.value === undefined || g.value === "") return;
    var conf = g.confidence || 0;
    if (best[key] !== undefined && best[key] >= conf && input.value) return;
    input.value = key === "quantity" ? formatNumber(g.value) : String(g.value);
    input.classList.add("ai-filled");
    best[key] = conf;
    setHint(key, g);
    setAlternatives(key, (g.alternatives || []).filter(function (a) { return a && String(a) !== input.value; })
      .slice(0, 4).map(String), input);
  }
  function suggestTags(tags) {
    var box = $("tag-suggest");
    if (!box || !tags || !tags.length) return;
    tags.slice().reverse().forEach(function (t) {
      var chip = box.querySelector('.chip-add[data-tag="' + t.replace(/"/g, "") + '"]');
      if (!chip) {
        chip = el("button", "chip chip-add", "+ " + t);
        chip.type = "button";
        chip.setAttribute("data-tag", t);
      }
      chip.classList.add("chip-suggest");
      chip.title = "Suggested from the ingredient — tap to add";
      box.insertBefore(chip, box.firstChild);
    });
    if (window.MedPi && window.MedPi.refreshChips) window.MedPi.refreshChips();
  }
  function applyStorage(g) {
    var select = $("f-storage");
    if (!g || !select || dirty["f-storage"]) return;
    select.value = g.value;
    setHint("storage", g);
    var more = select.closest("details");
    if (more) more.open = true;
    var location = $("f-location_id");
    if (g.value === "fridge" && location && !dirty["f-location_id"]) {
      Array.prototype.forEach.call(location.options, function (opt) {
        if (/fridge|refrigerator/i.test(opt.textContent)) location.value = opt.value;
      });
    }
  }
  function useExisting(med) {
    var hidden = $("medicine_id");
    var nameInput = $("f-name");
    if (!hidden || hidden.value || dirty["f-name"]) return;
    hidden.value = med.id;
    nameInput.value = med.name;
    var note = $("existing-note");
    var nameEl = $("existing-name");
    if (nameEl) nameEl.textContent = med.name + (med.strength ? " " + med.strength : "");
    if (note) note.hidden = false;
  }
  function renderLines(lines, used) {
    if (!lines || !lines.length) return;
    allLines = allLines.concat(lines);
    ocrList.textContent = "";
    allLines.forEach(function (line) {
      var li = el("li");
      li.appendChild(el("span", "conf", Math.round((line.confidence || 0) * 100) + "%"));
      var text = el("span", "", line.text);
      var upper = line.text.toUpperCase();
      if (used.some(function (u) { return u && (upper.indexOf(u) !== -1 || u.indexOf(upper) !== -1); })) text.className = "used";
      li.appendChild(text);
      ocrList.appendChild(li);
    });
    ocrBox.hidden = false;
  }

  // ---------------------------------------------------------------- image handling
  function viaImageElement(file) {
    return new Promise(function (resolve, reject) {
      var url = URL.createObjectURL(file);
      var img = new Image();
      img.onload = function () { resolve(img); };
      img.onerror = function () { URL.revokeObjectURL(url); reject(new Error("decode")); };
      img.src = url;
    });
  }
  function decode(file) {
    if (window.createImageBitmap) {
      return createImageBitmap(file, { imageOrientation: "from-image" }).catch(function () { return viaImageElement(file); });
    }
    return viaImageElement(file);
  }
  function downscale(file) {
    return decode(file).then(function (img) {
      var w = img.width || img.naturalWidth;
      var h = img.height || img.naturalHeight;
      var scale = Math.min(1, MAX_SIDE / Math.max(w, h));
      if (scale === 1 && file.type === "image/jpeg" && file.size < 4000000) return file;
      var canvas = document.createElement("canvas");
      canvas.width = Math.max(1, Math.round(w * scale));
      canvas.height = Math.max(1, Math.round(h * scale));
      canvas.getContext("2d").drawImage(img, 0, 0, canvas.width, canvas.height);
      // Re-encoding through a canvas also drops EXIF (including GPS location).
      return new Promise(function (resolve) { canvas.toBlob(function (blob) { resolve(blob || file); }, "image/jpeg", 0.9); });
    }).catch(function () { return file; });
  }
  function upload(blob, kind, filename) {
    var body = new FormData();
    body.append("file", blob, (filename || "photo").replace(/\.\w+$/, "") + ".jpg");
    body.append("kind", kind);
    return fetch("/api/v1/scans", { method: "POST", body: body, credentials: "same-origin" }).then(function (resp) {
      return resp.json().catch(function () { return {}; }).then(function (data) {
        if (!resp.ok) throw new Error(data.detail || ("Upload failed (" + resp.status + ")"));
        return data;
      });
    });
  }

  // ---------------------------------------------------------------- shots
  function addShot(file, kind) {
    var card = el("figure", "shot shot-busy");
    var img = el("img");
    img.alt = kind + " photo";
    img.src = URL.createObjectURL(file);
    var caption = el("figcaption", "shot-caption");
    caption.appendChild(el("span", "spinner"));
    caption.appendChild(el("span", "", "Reading…"));
    var remove = el("button", "shot-remove");
    remove.type = "button";
    remove.setAttribute("aria-label", "Remove photo");
    remove.appendChild(icon("i-x"));
    remove.addEventListener("click", function () {
      ["photo_ids", "scan_ids"].forEach(function (name) {
        (card.getAttribute("data-" + name) || "").split(",").forEach(function (id) {
          if (!id) return;
          var input = photoInputs.querySelector('input[name="' + name + '"][value="' + id + '"]');
          if (input) input.remove();
        });
      });
      card.remove();
    });
    card.appendChild(img);
    card.appendChild(caption);
    card.appendChild(remove);
    shots.appendChild(card);
    return card;
  }
  function finishShot(card, ok, text, result) {
    card.classList.remove("shot-busy");
    card.classList.add(ok ? "shot-done" : "shot-error");
    var caption = card.querySelector(".shot-caption");
    caption.textContent = "";
    caption.appendChild(icon(ok ? "i-check" : "i-alert"));
    caption.appendChild(el("span", "", text));
    if (!ok || !result) return;
    if (result.photo && result.photo.redacted) card.appendChild(el("p", "shot-note", "Personal details blurred"));
    var actions = el("div", "shot-actions");
    var pick = el("button", "btn btn-sm", "Select date area");
    pick.type = "button";
    pick.addEventListener("click", function () { openRegion(result.scan_id, result.photo.url); });
    actions.appendChild(pick);
    card.appendChild(actions);
  }
  function remember(card, name, id) {
    var ids = (card.getAttribute("data-" + name) || "").split(",").filter(Boolean);
    ids.push(String(id));
    card.setAttribute("data-" + name, ids.join(","));
    addHidden(name, id);
  }

  function describe(result) {
    var s = result.suggestions || {};
    var secs = ((result.duration_ms || 0) / 1000).toFixed(1);
    var expiry = s.expiry;
    if (!expiry) {
      var why = (result.warnings || [])[0] || "No expiry date found yet.";
      setStatus(why + (vlmEnabled ? " You can also ask the Mac from “Select date area”." : ""), "error");
      return s.name ? String(s.name.value) : "No date found";
    }
    var tier = expiry.tier;
    if (tier === "confident") setStatus("Found " + expiry.label + (expiry.source === "barcode" ? " in the 2D barcode" : "") + " (" + secs + " s). Tap it to confirm.", "ok");
    else if (tier === "choose") setStatus("Found possible expiry dates (" + secs + " s) — tap the right one.", "ok");
    else setStatus("Not sure about the date — tap it if it's right, draw a box around the date, or type it.", "error");
    return "Exp " + expiry.label;
  }
  function apply(result, card) {
    lastScan = { id: result.scan_id, url: result.photo && result.photo.url };
    if (result.photo) remember(card, "photo_ids", result.photo.id);
    if (result.scan_id) remember(card, "scan_ids", result.scan_id);
    if (result.matched_medicine) useExisting(result.matched_medicine);
    var s = result.suggestions || {};
    Object.keys(FIELDS).forEach(function (key) { if (s[key]) fillField(key, s[key]); });
    if (s.expiry) offerExpiry(Object.assign({}, s.expiry, { label: s.expiry.label }), null);
    if (s.mfg_date && $("mfg_date") && !$("mfg_date").value) $("mfg_date").value = s.mfg_date.value;
    if (s.storage) applyStorage(s.storage);
    suggestTags(result.tags);
    if (result.barcode) {
      var bc = $("barcode");
      if (bc && !bc.value) bc.value = result.barcode;
    }
    var used = ["expiry", "name", "batch", "strength"].map(function (k) { return s[k] && s[k].raw ? String(s[k].raw).toUpperCase() : ""; });
    renderLines(result.lines, used);
    return describe(result);
  }

  function handle(files, kind) {
    Array.prototype.forEach.call(files, function (file) {
      var card = addShot(file, kind);
      pending += 1;
      updateGate();
      setStatus("Reading " + pending + " photo" + (pending > 1 ? "s" : "") + "… this can take a few seconds on the Pi.", "busy");
      downscale(file)
        .then(function (blob) { return upload(blob, kind, file.name); })
        .then(function (result) { finishShot(card, true, apply(result, card), result); })
        .catch(function (err) {
          finishShot(card, false, err.message || "Failed");
          setStatus(err.message || "Upload failed", "error");
        })
        .then(function () { pending -= 1; updateGate(); });
    });
  }
  scanner.querySelectorAll("input[type=file][data-kind]").forEach(function (input) {
    input.addEventListener("change", function () {
      if (input.files && input.files.length) handle(input.files, input.getAttribute("data-kind"));
      input.value = ""; // allow picking the same file again
    });
  });

  // ---------------------------------------------------------------- region selection (step 6 of the cascade)
  var overlay = $("region-overlay");
  var stage = $("region-stage");
  var regionImg = $("region-img");
  var regionBox = $("region-box");
  var readBtn = $("region-read");
  var vlmBtn = $("region-vlm");
  var region = null;
  var regionScanId = null;
  var dragStart = null;

  function openRegion(scanId, url) {
    if (!overlay) return;
    regionScanId = scanId;
    region = null;
    regionBox.hidden = true;
    readBtn.disabled = true;
    regionImg.src = url;
    overlay.hidden = false;
    document.body.classList.add("no-scroll");
  }
  function closeRegion() {
    overlay.hidden = true;
    document.body.classList.remove("no-scroll");
  }
  function point(event) {
    var r = regionImg.getBoundingClientRect();
    return {
      x: Math.min(1, Math.max(0, (event.clientX - r.left) / r.width)),
      y: Math.min(1, Math.max(0, (event.clientY - r.top) / r.height))
    };
  }
  function drawRegion() {
    if (!region) { regionBox.hidden = true; return; }
    regionBox.hidden = false;
    regionBox.style.left = region[0] * 100 + "%";
    regionBox.style.top = region[1] * 100 + "%";
    regionBox.style.width = (region[2] - region[0]) * 100 + "%";
    regionBox.style.height = (region[3] - region[1]) * 100 + "%";
  }
  if (overlay) {
    stage.addEventListener("pointerdown", function (event) {
      event.preventDefault();
      stage.setPointerCapture(event.pointerId);
      dragStart = point(event);
      region = [dragStart.x, dragStart.y, dragStart.x, dragStart.y];
      drawRegion();
    });
    stage.addEventListener("pointermove", function (event) {
      if (!dragStart) return;
      var p = point(event);
      region = [Math.min(dragStart.x, p.x), Math.min(dragStart.y, p.y), Math.max(dragStart.x, p.x), Math.max(dragStart.y, p.y)];
      drawRegion();
    });
    stage.addEventListener("pointerup", function () {
      dragStart = null;
      var ok = region && region[2] - region[0] > 0.02 && region[3] - region[1] > 0.02;
      if (!ok) { region = null; drawRegion(); }
      readBtn.disabled = !ok;
    });
    $("region-cancel").addEventListener("click", closeRegion);
    overlay.addEventListener("click", function (event) { if (event.target === overlay) closeRegion(); });
    document.addEventListener("keydown", function (event) { if (event.key === "Escape" && !overlay.hidden) closeRegion(); });
    readBtn.addEventListener("click", function () { runRegion("region"); });
    if (vlmBtn) vlmBtn.addEventListener("click", function () { runRegion("vlm"); });
  }
  function runRegion(kind) {
    var scanId = regionScanId;
    var box = region ? { box: region } : null;
    closeRegion();
    if (kind === "region" && !box) return;
    pending += 1;
    updateGate();
    setStatus(kind === "vlm" ? "Asking the model on your Mac… this can take up to half a minute." : "Reading the selected area…", "busy");
    postJSON("/api/v1/scans/" + scanId + "/" + (kind === "vlm" ? "vlm" : "region"), box)
      .then(function (res) {
        if (res.scan_id) addHidden("scan_ids", res.scan_id);
        if (res.expiry) {
          offerExpiry(Object.assign({}, res.expiry, { label: res.expiry.label }), kind === "vlm" ? "vlm" : "region");
          setStatus("Found " + res.expiry.label + (kind === "vlm" ? " (Mac model)" : " in the selected area") + " — tap it to confirm.", "ok");
        } else {
          setStatus((res.warnings || [])[0] || "No date found there.", "error");
        }
        renderLines(res.lines, []);
      })
      .catch(function (err) { setStatus(err.message || "Failed", "error"); })
      .then(function () { pending -= 1; updateGate(); });
  }

  updateGate();
})();
