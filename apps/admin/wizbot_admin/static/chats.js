// Chats page (WIZ-27): load more users and older messages on scroll, keep the conversation
// scrolled to the latest message, and show times in the viewer's time zone.
// Pages render fully without this script; it only adds loading on scroll.
(function () {
  "use strict";
  var root = document.querySelector("[data-chats]");
  if (!root) return;

  var timeList = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });
  var dayList = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short" });
  var fullDate = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric" });
  var msgTime = new Intl.DateTimeFormat(undefined, {
    day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  });

  function localTimes(scope) {
    var now = new Date();
    scope.querySelectorAll("time[datetime]").forEach(function (el) {
      var d = new Date(el.getAttribute("datetime"));
      if (isNaN(d)) return;
      el.title = msgTime.format(d);
      if (el.dataset.format === "message") {
        el.textContent = msgTime.format(d);
      } else if (d.toDateString() === now.toDateString()) {
        el.textContent = timeList.format(d);
      } else if (d.getFullYear() === now.getFullYear()) {
        el.textContent = dayList.format(d);
      } else {
        el.textContent = fullDate.format(d);
      }
    });
  }

  // Fetch the fragment a sentinel points at and put its items in place of the sentinel.
  // `prepend` keeps the scroll position steady when older messages are added above.
  function loadMore(sentinel, container, scroller, prepend) {
    if (sentinel.dataset.loading) return;
    sentinel.dataset.loading = "1";
    var button = sentinel.querySelector("button");
    if (button) { button.disabled = true; button.textContent = "Loading…"; }
    fetch(sentinel.dataset.more, { credentials: "same-origin", headers: { Accept: "text/html" } })
      .then(function (res) {
        if (!res.ok || !res.headers.get("X-Chats-Fragment")) throw new Error("HTTP " + res.status);
        return res.text();
      })
      .then(function (html) {
        var tpl = document.createElement("template");
        tpl.innerHTML = html;
        // Pages are stable, but skip any item already shown so nothing appears twice.
        tpl.content.querySelectorAll("[data-id]").forEach(function (el) {
          if (container.querySelector('[data-id="' + el.dataset.id + '"]')) el.remove();
        });
        localTimes(tpl.content);
        var before = scroller.scrollHeight;
        var nodes = Array.prototype.slice.call(tpl.content.children);
        sentinel.replaceWith(tpl.content);
        if (prepend) scroller.scrollTop += scroller.scrollHeight - before;
        nodes.forEach(function (n) { if (n.matches(".more")) watch(n, container, scroller, prepend); });
      })
      .catch(function () {
        delete sentinel.dataset.loading;
        if (button) { button.disabled = false; button.textContent = "Couldn't load. Retry"; }
        sentinel.classList.add("more-error");
      });
  }

  function watch(sentinel, container, scroller, prepend) {
    var button = sentinel.querySelector("button");
    if (button) button.addEventListener("click", function () { loadMore(sentinel, container, scroller, prepend); });
    if (!("IntersectionObserver" in window)) return;
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (e) {
        if (e.isIntersecting && !sentinel.classList.contains("more-error")) {
          io.disconnect();
          loadMore(sentinel, container, scroller, prepend);
        }
      });
    }, { root: scroller, rootMargin: "200px" });
    io.observe(sentinel);
  }

  localTimes(root);

  var list = root.querySelector("[data-list]");
  if (list) {
    var listMore = list.querySelector(".more");
    if (listMore) watch(listMore, list, list, false);
    var active = list.querySelector(".is-active");
    if (active && active.scrollIntoView) active.scrollIntoView({ block: "nearest" });
  }

  var messages = root.querySelector("[data-messages]");
  if (messages) {
    messages.scrollTop = messages.scrollHeight; // open at the latest message
    var older = messages.querySelector(".more-older");
    // Start watching for scroll-up only after the jump to the bottom.
    if (older) requestAnimationFrame(function () { watch(older, messages, messages, true); });
  }
})();
