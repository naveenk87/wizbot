// Knowledge item page (WIZ-61): live character count and checks on the edit form, local
// times, and a disabled button while saving. The page works without this script; the server
// checks every limit again either way.
(function () {
  "use strict";
  var root = document.querySelector("[data-kb-item]");
  if (!root) return;
  var form = root.querySelector("[data-kb-edit]");
  var textarea = root.querySelector("[data-kb-text]");
  var count = root.querySelector("[data-kb-count]");
  var textError = root.querySelector("[data-kb-text-error]");
  var maxChars = parseInt(form.dataset.maxChars, 10);
  var fmt = new Intl.NumberFormat();
  var timeFmt = new Intl.DateTimeFormat(undefined, {
    day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  });

  root.querySelectorAll("time[datetime]").forEach(function (el) {
    var d = new Date(el.getAttribute("datetime"));
    if (!isNaN(d)) el.textContent = timeFmt.format(d);
  });

  // Count Unicode code points, as the server does (an emoji is one character, not two).
  function charCount(value) {
    var pairs = value.match(/[\uD800-\uDBFF][\uDC00-\uDFFF]/g);
    return value.length - (pairs ? pairs.length : 0);
  }

  function checkText() {
    if (!textarea) return "";
    var n = charCount(textarea.value.replace(/\r\n?/g, "\n"));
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

  function showError(message) {
    if (!textError) return;
    textError.textContent = message || "";
    textError.hidden = !message;
    textarea.setAttribute("aria-invalid", message ? "true" : "false");
  }

  var tried = textError ? !textError.hidden : false;
  if (textarea) {
    var onText = function () {
      var problem = checkText();
      showError(count.classList.contains("is-over") || tried ? problem : "");
    };
    textarea.addEventListener("input", onText);
    onText();
  }

  var submit = form.querySelector("[data-kb-submit]");
  form.addEventListener("submit", function (e) {
    tried = true;
    var problem = checkText();
    showError(problem);
    if (problem) {
      e.preventDefault();
      textarea.focus();
      return;
    }
    submit.disabled = true;
    submit.textContent = "Saving…";
  });
  window.addEventListener("pageshow", function () {
    submit.disabled = false;
    submit.textContent = "Save changes";
  });
})();
