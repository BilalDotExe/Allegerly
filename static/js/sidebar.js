/* Sidebar groups open and close, and the sidebar remembers what you chose.
   The group holding the current page always stays open. Loaded straight after
   the sidebar markup so groups are set before the page first paints.

   The desktop sidebar can also collapse to icons. The choice is saved under
   "sidebar" and applied in base.html before paint (data-sidebar on <html>). */
(function () {
  "use strict";
  var KEY = "sidebar-groups";
  var root = document.documentElement;
  var saved = {};
  try { saved = JSON.parse(localStorage.getItem(KEY)) || {}; } catch (e) { saved = {}; }

  function collapsed() { return root.getAttribute("data-sidebar") === "collapsed"; }

  /* Only the desktop sidebar collapses; the phone drawer shares the nav markup. */
  var aside = document.querySelector(".app-sidebar");
  var groups = aside ? aside.querySelectorAll(".nav-group") : [];

  document.querySelectorAll(".nav-group").forEach(function (group) {
    var key = group.getAttribute("data-group");
    if (!group.classList.contains("has-active") && key in saved) group.open = saved[key];
    group.addEventListener("toggle", function () {
      /* While collapsed every group is forced open; don't save that. */
      if (collapsed() && aside && aside.contains(group)) return;
      saved[key] = group.open;
      try { localStorage.setItem(KEY, JSON.stringify(saved)); } catch (e) { /* private window: just don't remember */ }
    });
  });

  /* Screen readers announce the highlighted link as the current page. */
  document.querySelectorAll(".side-link.active").forEach(function (a) { a.setAttribute("aria-current", "page"); });

  if (!aside) return;
  var toggle = aside.querySelector("[data-sidebar-toggle]");

  /* Collapsed: icons only, so every group is shown open and its heading
     (just a divider now) is taken out of the tab order. */
  function apply() {
    var on = collapsed();
    groups.forEach(function (group) {
      var summary = group.querySelector("summary");
      if (on) {
        group.open = true;
        summary.setAttribute("tabindex", "-1");
      } else {
        var key = group.getAttribute("data-group");
        if (!group.classList.contains("has-active") && key in saved) group.open = saved[key];
        summary.removeAttribute("tabindex");
      }
    });
    if (toggle) {
      toggle.setAttribute("aria-expanded", on ? "false" : "true");
      toggle.setAttribute("aria-label", on ? "Expand sidebar" : "Collapse sidebar");
      var icon = toggle.querySelector("i");
      icon.classList.toggle("fa-angles-left", !on);
      icon.classList.toggle("fa-angles-right", on);
    }
  }
  apply();

  if (toggle) {
    toggle.addEventListener("click", function () {
      if (collapsed()) root.removeAttribute("data-sidebar"); else root.setAttribute("data-sidebar", "collapsed");
      try { localStorage.setItem("sidebar", collapsed() ? "collapsed" : "open"); } catch (e) { /* not remembered */ }
      hideTip();
      apply();
    });
  }

  /* Collapsed labels: a small tooltip beside the icon on hover and on keyboard
     focus. It is visual only; each link keeps its text for screen readers. */
  var tip = document.createElement("div");
  tip.className = "side-tip";
  tip.setAttribute("aria-hidden", "true");
  document.body.appendChild(tip);

  function showTip(link) {
    if (!collapsed()) return;
    var label = link.querySelector(".side-label");
    var text = label ? label.textContent.trim() : link.getAttribute("aria-label");
    if (!text) return;
    var r = link.getBoundingClientRect();
    tip.textContent = text;
    tip.style.top = (r.top + r.height / 2) + "px";
    tip.style.left = (r.right + 10) + "px";
    tip.classList.add("on");
  }
  function hideTip() { tip.classList.remove("on"); }

  var TIPPED = ".side-link, .sidebar-toggle";
  aside.addEventListener("mouseover", function (e) {
    var link = e.target.closest(TIPPED);
    if (link) showTip(link); else hideTip();
  });
  aside.addEventListener("mouseleave", hideTip);
  aside.addEventListener("focusin", function (e) {
    var link = e.target.closest(TIPPED);
    if (link) showTip(link);
  });
  aside.addEventListener("focusout", hideTip);
  aside.querySelector(".side-nav").addEventListener("scroll", hideTip, { passive: true });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") hideTip(); });
})();
