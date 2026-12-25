/* On phones the statement tabs scroll sideways; make sure the current one is in view. */
(function () {
  "use strict";
  var tabs = document.querySelector(".statement-tabs"),
      active = tabs && tabs.querySelector(".active");
  if (!active || tabs.scrollWidth <= tabs.clientWidth) return;
  var offset = active.getBoundingClientRect().left - tabs.getBoundingClientRect().left + tabs.scrollLeft;
  tabs.scrollLeft = offset - (tabs.clientWidth - active.offsetWidth) / 2;
})();
