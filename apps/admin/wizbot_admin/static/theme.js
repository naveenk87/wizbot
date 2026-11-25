// Theme toggle (WIZ-31): switch System -> Light -> Dark in the page, at once, and remember the
// choice in the wizbot_theme cookie. The server reads that cookie and renders <html
// data-theme>, so later pages start in the right theme. Without this script the toggle's form
// posts to /theme instead, which does the same with a reload.
(function () {
  "use strict";
  var form = document.querySelector("[data-theme-toggle]");
  if (!form) return;

  var ORDER = ["system", "light", "dark"];
  var LABELS = { system: "System", light: "Light", dark: "Dark" };
  var BAR = { light: "#008069", dark: "#0b141a" };
  var button = form.querySelector("button");
  var input = form.elements.theme;

  function nextOf(theme) {
    return ORDER[(ORDER.indexOf(theme) + 1) % ORDER.length];
  }

  function setBarColour(theme) {
    document.querySelectorAll('meta[name="theme-color"]').forEach(function (m) { m.remove(); });
    function add(colour, media) {
      var meta = document.createElement("meta");
      meta.name = "theme-color";
      meta.content = colour;
      if (media) meta.media = media;
      document.head.appendChild(meta);
    }
    if (theme === "system") {
      add(BAR.light, "(prefers-color-scheme: light)");
      add(BAR.dark, "(prefers-color-scheme: dark)");
    } else {
      add(BAR[theme]);
    }
  }

  function apply(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    document.cookie = "wizbot_theme=" + theme + "; Max-Age=31536000; Path=/; SameSite=Lax" +
      (location.protocol === "https:" ? "; Secure" : "");
    var upcoming = nextOf(theme);
    var label = "Theme: " + LABELS[theme] + ". Switch to " + LABELS[upcoming];
    button.setAttribute("data-choice", theme);
    button.setAttribute("aria-label", label);
    button.setAttribute("title", label);
    input.value = upcoming;
    setBarColour(theme);
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    var theme = input.value;
    apply(ORDER.indexOf(theme) === -1 ? "system" : theme);
  });
})();
