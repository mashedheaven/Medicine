// MedPi — small progressive enhancements. Every page works without this file.
(function () {
  "use strict";

  // Confirm destructive actions: <form data-confirm="Really?">
  document.addEventListener("submit", function (event) {
    var form = event.target;
    var message = form.getAttribute && form.getAttribute("data-confirm");
    if (message && !window.confirm(message)) {
      event.preventDefault();
    }
  });

  // Auto-submit filters / "move to" selects.
  document.addEventListener("change", function (event) {
    var el = event.target;
    if (el.matches && el.matches("select[data-autosubmit]") && el.form) {
      if (el.value === "" && el.form.querySelector("[name=location_id]") === el) return;
      if (el.form.requestSubmit) el.form.requestSubmit(); else el.form.submit();
    }
  });

  // Expiry precision: show the month or the date input, carrying the value across.
  function lastDayOfMonth(ym) {
    var parts = ym.split("-");
    var y = parseInt(parts[0], 10), m = parseInt(parts[1], 10);
    var d = new Date(y, m, 0).getDate();
    return ym + "-" + String(d).padStart(2, "0");
  }
  function syncExpiry(box) {
    var checked = box.querySelector("input[name=expiry_precision]:checked");
    var precision = checked ? checked.value : "month";
    var month = box.querySelector("[data-for=month]");
    var day = box.querySelector("[data-for=day]");
    if (!month || !day) return;
    if (precision === "day") {
      if (!day.value && /^\d{4}-\d{2}$/.test(month.value)) day.value = lastDayOfMonth(month.value);
      day.hidden = false; month.hidden = true;
    } else {
      if (!month.value && /^\d{4}-\d{2}-\d{2}$/.test(day.value)) month.value = day.value.slice(0, 7);
      month.hidden = false; day.hidden = true;
    }
  }
  document.querySelectorAll("[data-expiry]").forEach(function (box) {
    box.addEventListener("change", function (event) {
      if (event.target.name === "expiry_precision") syncExpiry(box);
    });
  });
  window.MedPi = window.MedPi || {};
  window.MedPi.syncExpiry = syncExpiry;

  // Tag suggestion chips append to the tags field.
  function currentTags(input) {
    return input.value.split(",").map(function (t) { return t.trim().toLowerCase(); }).filter(Boolean);
  }
  function refreshChips(input) {
    var tags = currentTags(input);
    document.querySelectorAll(".chip-add[data-tag]").forEach(function (chip) {
      chip.classList.toggle("chip-used", tags.indexOf(chip.getAttribute("data-tag")) !== -1);
    });
  }
  var tagInput = document.getElementById("f-tags");
  if (tagInput) {
    refreshChips(tagInput);
    tagInput.addEventListener("input", function () { refreshChips(tagInput); });
    document.addEventListener("click", function (event) {
      var chip = event.target.closest && event.target.closest(".chip-add[data-tag]");
      if (!chip) return;
      event.preventDefault();
      var tags = currentTags(tagInput);
      var tag = chip.getAttribute("data-tag");
      if (tags.indexOf(tag) === -1) tags.push(tag);
      tagInput.value = tags.join(", ");
      tagInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    window.MedPi.refreshChips = function () { refreshChips(tagInput); };
  }

  // Print buttons on the report page (inline handlers are blocked by the CSP).
  document.addEventListener("click", function (event) {
    if (event.target.closest && event.target.closest("[data-print]")) window.print();
  });

  // +/- steppers for "log use".
  document.addEventListener("click", function (event) {
    var btn = event.target.closest && event.target.closest("[data-step]");
    if (!btn) return;
    var input = btn.parentElement.querySelector("input");
    var value = parseFloat((input.value || "0").replace(",", ".")) || 0;
    var next = Math.max(1, value + parseFloat(btn.getAttribute("data-step")));
    input.value = String(next);
  });

  // "Save as a different medicine" on the add form.
  var detach = document.getElementById("detach-medicine");
  if (detach) {
    detach.addEventListener("click", function () {
      var hidden = document.getElementById("medicine_id");
      if (hidden) hidden.value = "";
      var note = document.getElementById("existing-note");
      if (note) note.hidden = true;
      var name = document.getElementById("f-name");
      if (name) name.focus();
    });
  }
})();
