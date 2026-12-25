/* New journal entry: add and remove lines, keep line numbers and the
   debit/credit totals up to date, and only allow saving once they balance. */
(function () {
  "use strict";
  var form = document.querySelector(".ledger-entry-form");
  if (!form) return;
  var body = form.querySelector("#entry-lines tbody"),
      totalForms = form.querySelector("[name$='-TOTAL_FORMS']"),
      template = document.getElementById("entry-line-template"),
      bar = document.getElementById("entry-balance"),
      save = document.getElementById("save-entry"),
      memo = form.querySelector("[name='memo']");   /* "What is this for?" is required */

  function field(row, name) { return row.querySelector("[name$='-" + name + "']"); }
  function cents(input) { return Math.round((parseFloat(input.value) || 0) * 100); }
  function money(c) { return "$" + (c / 100).toFixed(2).replace(/\B(?=(\d{3})+(?!\d))/g, ","); }

  /* Form indexes must run 0, 1, 2... with no gaps, so renumber after a removal. */
  function reindex() {
    var rows = body.querySelectorAll("tr.line-row");
    rows.forEach(function (row, i) {
      row.querySelectorAll("[name]").forEach(function (el) {
        el.name = el.name.replace(/-\d+-/, "-" + i + "-");
        if (el.id) el.id = el.id.replace(/-\d+-/, "-" + i + "-");
      });
      row.querySelector(".line-no").textContent = i + 1;
      row.querySelectorAll("[aria-label]").forEach(function (el) {
        var label = el.getAttribute("aria-label").replace(/(, line \d+)?$/, "");
        el.setAttribute("aria-label", el.classList.contains("line-del-btn") ? "Remove line " + (i + 1) : label + ", line " + (i + 1));
      });
    });
    totalForms.value = rows.length;
  }

  function refresh() {
    var debit = 0, credit = 0, lines = 0;
    body.querySelectorAll("tr.line-row").forEach(function (row) {
      var d = cents(field(row, "debit")), c = cents(field(row, "credit"));
      debit += d; credit += c;
      if ((d || c) && field(row, "account").value) lines += 1;
    });
    bar.querySelector("[data-total='debit']").textContent = money(debit);
    bar.querySelector("[data-total='credit']").textContent = money(credit);
    var state = bar.querySelector("[data-state]"),
        balanced = debit > 0 && debit === credit && lines >= 2,
        ok = balanced && memo.value.trim() !== "";
    if (!debit && !credit) state.textContent = "Enter amounts";
    else if (debit === credit && lines < 2) state.textContent = "Choose an account for each amount";
    else if (debit === credit) state.textContent = ok ? "Balanced" : "Balanced: add what this is for";
    else state.textContent = "Off by " + money(Math.abs(debit - credit));
    bar.classList.toggle("is-balanced", balanced);
    bar.classList.toggle("is-off", !balanced && (debit > 0 || credit > 0));
    save.disabled = !ok;
  }

  body.addEventListener("input", function (e) {
    /* A line is a debit or a credit: typing in one side clears the other. */
    var row = e.target.closest("tr");
    if (e.target.name && /-debit$/.test(e.target.name) && e.target.value) field(row, "credit").value = "";
    if (e.target.name && /-credit$/.test(e.target.name) && e.target.value) field(row, "debit").value = "";
    refresh();
  });
  body.addEventListener("change", refresh);
  memo.addEventListener("input", refresh);

  body.addEventListener("click", function (e) {
    var del = e.target.closest(".line-del-btn");
    if (!del) return;
    if (body.querySelectorAll("tr.line-row").length <= 2) {
      var row = del.closest("tr");   /* keep two lines: just clear this one */
      ["account", "memo", "debit", "credit"].forEach(function (n) { field(row, n).value = ""; });
    } else {
      del.closest("tr").remove();
      reindex();
    }
    refresh();
    document.getElementById("add-line").focus();
  });

  document.getElementById("add-line").addEventListener("click", function () {
    var index = Number(totalForms.value);
    body.insertAdjacentHTML("beforeend", template.innerHTML.replace(/__prefix__/g, index));
    reindex();
    refresh();
    field(body.lastElementChild, "account").focus();
  });

  while (body.querySelectorAll("tr.line-row").length < 2) document.getElementById("add-line").click();
  reindex();
  refresh();
})();
