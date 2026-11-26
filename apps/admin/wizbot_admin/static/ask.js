// Ask page (WIZ-34): a loading state while WizBot answers, asking through POST /api/ask, and
// thumbs up or down without reloading. The answer arrives whole (it is never streamed); once
// it is logged the page opens it at /ask?q=<id>, which renders from the log without asking the
// model again. Without this script the form posts normally and the page simply waits.
(function () {
  "use strict";
  var root = document.querySelector("[data-ask]");
  if (!root) return;

  var form = root.querySelector("[data-ask-form]");
  var submit = root.querySelector("[data-ask-submit]");
  var result = root.querySelector("[data-ask-result]");
  var thinking = root.querySelector("[data-ask-thinking]");
  var answerArea = root.querySelector("[data-ask-answer]");
  var errorBox = root.querySelector("[data-ask-error]");
  var question = root.querySelector("[data-ask-question]");

  function setLoading(on) {
    submit.disabled = on;
    submit.textContent = on ? "Asking..." : "Ask";
    thinking.hidden = !on;
    answerArea.hidden = on;
    result.setAttribute("aria-busy", on ? "true" : "false");
    if (on) errorBox.hidden = true;
  }

  function showError(message) {
    setLoading(false);
    errorBox.textContent = message;
    errorBox.hidden = false;
  }

  // Enter asks; Shift+Enter adds a new line.
  question.addEventListener("keydown", function (e) {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      if (form.requestSubmit) form.requestSubmit(); else form.submit();
    }
  });

  form.addEventListener("submit", function (e) {
    if (submit.disabled) { e.preventDefault(); return; }
    if (!window.fetch) { setLoading(true); return; }  // the normal post shows the answer
    e.preventDefault();
    var data = new FormData(form);
    var body = {};
    data.forEach(function (value, key) { body[key] = value; });
    if (!String(body.question || "").trim()) {
      showError("Type a question to ask.");
      question.focus();
      return;
    }
    setLoading(true);
    result.scrollIntoView({ block: "nearest", behavior: "smooth" });
    fetch("/api/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify(body),
      credentials: "same-origin",
    })
      .then(function (resp) {
        return resp.json().catch(function () { return {}; }).then(function (json) {
          return { ok: resp.ok, status: resp.status, json: json };
        });
      })
      .then(function (r) {
        if (r.ok && r.json.id) {
          window.location.assign("/ask?q=" + encodeURIComponent(r.json.id));
        } else if (r.status === 401) {
          window.location.assign("/login?next=/ask");
        } else {
          showError(r.json.detail || "Something went wrong. Try again.");
        }
      })
      .catch(function () {
        showError("Couldn't reach WizBot. Check your connection and try again.");
      });
  });

  // Ratings: save without leaving the page; a second press on the same thumb clears it.
  var rating = root.querySelector("[data-ask-rating]");
  if (rating && window.fetch) {
    rating.addEventListener("click", function (e) {
      var button = e.target.closest("button[data-rating]");
      if (!button) return;
      e.preventDefault();
      var body = new URLSearchParams();
      body.set("rating", button.value);
      fetch(rating.action, {
        method: "POST",
        headers: { "Accept": "application/json" },
        body: body,
        credentials: "same-origin",
      })
        .then(function (resp) { if (!resp.ok) throw new Error(); return resp.json(); })
        .then(function (json) {
          rating.querySelectorAll("button[data-rating]").forEach(function (b) {
            var on = json.rating === b.dataset.rating;
            b.setAttribute("aria-pressed", on ? "true" : "false");
            b.value = on ? "" : b.dataset.rating;
          });
        })
        .catch(function () { rating.requestSubmit ? rating.requestSubmit(button) : rating.submit(); });
    });
  }

  // Times in the history list, in the viewer's time zone.
  var fmt = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  root.querySelectorAll("time[datetime]").forEach(function (t) {
    var d = new Date(t.getAttribute("datetime"));
    if (!isNaN(d)) t.textContent = fmt.format(d);
  });
})();
