// Knowledge page (WIZ-6): live character count and checks before submitting, a confirm step
// before deleting, local times, and refreshing the list while items are still processing.
// The page works without this script; the server checks every limit again either way.
(function () {
  "use strict";
  var root = document.querySelector("[data-knowledge]");
  if (!root) return;

  var form = root.querySelector("[data-kb-form]");
  var textarea = root.querySelector("[data-kb-text]");
  var count = root.querySelector("[data-kb-count]");
  var textError = root.querySelector("[data-kb-text-error]");
  var fileInput = root.querySelector("[data-kb-file]");
  var fileError = root.querySelector("[data-kb-file-error]");
  var maxChars = parseInt(form.dataset.maxChars, 10);
  var maxBytes = parseInt(form.dataset.maxBytes, 10);
  var fmt = new Intl.NumberFormat();
  var timeFmt = new Intl.DateTimeFormat(undefined, {
    day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  });

  function selectedType() {
    var checked = form.querySelector("input[name=type]:checked");
    return checked ? checked.value : "text";
  }

  // Count Unicode code points, as the server does (an emoji is one character, not two).
  function charCount(value) {
    var pairs = value.match(/[\uD800-\uDBFF][\uDC00-\uDFFF]/g);
    return value.length - (pairs ? pairs.length : 0);
  }

  function showError(el, input, message) {
    el.textContent = message || "";
    el.hidden = !message;
    if (input) input.setAttribute("aria-invalid", message ? "true" : "false");
  }

  function checkText() {
    var n = charCount(textarea.value);
    var over = n > maxChars;
    count.textContent = fmt.format(n) + " / " + fmt.format(maxChars) + " characters" +
      (over ? " — " + fmt.format(n - maxChars) + " over the limit" : "");
    count.classList.toggle("is-over", over);
    if (over) {
      return "The text is " + fmt.format(n) + " characters. The limit is " + fmt.format(maxChars) +
        "; split it into more than one item.";
    }
    if (!textarea.value.trim()) return "Paste some text to add.";
    return "";
  }

  function checkFile() {
    var file = fileInput.files && fileInput.files[0];
    if (!file) return "Choose a file to upload.";
    if (!/\.(pdf|docx|txt)$/i.test(file.name)) {
      return file.name + " isn't a supported file. Upload PDF, Word or Text (.pdf, .docx, .txt).";
    }
    if (file.size > maxBytes) {
      return file.name + " is larger than the " + (maxBytes / 1024 / 1024) + " MB limit.";
    }
    if (file.size === 0) return file.name + " is empty.";
    return "";
  }

  // The count updates on every keystroke and paste; the "empty" message only after submitting.
  // A message the server sent back (the form was submitted) stays until the text is fixed.
  var tried = !textError.hidden;
  function onText() {
    var problem = checkText();
    var over = count.classList.contains("is-over");
    showError(textError, textarea, over || tried ? problem : "");
  }
  textarea.addEventListener("input", onText);
  onText();
  fileInput.addEventListener("change", function () { showError(fileError, fileInput, checkFile()); });

  form.addEventListener("submit", function (e) {
    tried = true;
    var type = selectedType();
    var problem = "";
    if (type === "text") { problem = checkText(); showError(textError, textarea, problem); }
    if (type === "file") { problem = checkFile(); showError(fileError, fileInput, problem); }
    if (problem) {
      e.preventDefault();
      (type === "text" ? textarea : fileInput).focus();
      return;
    }
    // Only send the chosen source: don't upload a file chosen earlier with the text option.
    if (type !== "file") fileInput.disabled = true;
    if (type !== "text") textarea.disabled = true;
    var submit = form.querySelector("[data-kb-submit]");
    submit.disabled = true;
    submit.textContent = "Adding…";
  });
  // Coming back with the browser's back button must not leave the form disabled.
  window.addEventListener("pageshow", function () {
    fileInput.disabled = false;
    textarea.disabled = false;
    var submit = form.querySelector("[data-kb-submit]");
    submit.disabled = false;
    submit.textContent = "Add knowledge";
  });

  // ----- The list -----
  var rows = root.querySelector("[data-kb-rows]");

  function localTimes(scope) {
    scope.querySelectorAll("time[datetime]").forEach(function (el) {
      var d = new Date(el.getAttribute("datetime"));
      if (!isNaN(d)) el.textContent = timeFmt.format(d);
    });
  }

  function confirmDeletes(scope) {
    scope.querySelectorAll("[data-kb-delete]").forEach(function (f) {
      f.addEventListener("submit", function (e) {
        if (!window.confirm("Delete “" + f.dataset.title + "”? The chatbot stops using it.")) {
          e.preventDefault();
        }
      });
    });
  }

  function processing() {
    return rows.querySelector('[data-status="pending"], [data-status="processing"]') !== null;
  }

  // While anything is pending or processing, fetch the rows again, backing off to 30 seconds.
  var delay = 3000;
  function poll() {
    if (!processing() || document.hidden) { schedule(); return; }
    fetch("/knowledge/_rows", { credentials: "same-origin", headers: { Accept: "text/html" } })
      .then(function (res) {
        if (!res.ok || !res.headers.get("X-Knowledge-Fragment")) throw new Error("HTTP " + res.status);
        return res.text();
      })
      .then(function (html) {
        rows.innerHTML = html;
        localTimes(rows);
        confirmDeletes(rows);
      })
      .catch(function () { /* try again next time */ })
      .then(schedule);
  }
  function schedule() {
    delay = Math.min(delay * 1.5, 30000);
    window.setTimeout(poll, delay);
  }

  localTimes(rows);
  confirmDeletes(rows);
  window.setTimeout(poll, delay);
})();
