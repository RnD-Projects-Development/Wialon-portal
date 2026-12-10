// Dashboard: vehicle table search, 'violators only' switch and column sorting.
(function () {
  function tableUX() {
    const table = document.getElementById("vehTable");
    const body = table.tBodies[0];
    const search = document.getElementById("tblSearch");
    const onlyV = document.getElementById("onlyViolators");
    function filter() {
      const q = search.value.trim().toLowerCase();
      [...body.rows].forEach(tr => {
        const hit = !q || tr.textContent.toLowerCase().includes(q);
        const viol = !onlyV.checked || +tr.dataset.viol > 0;
        tr.style.display = hit && viol ? "" : "none";
      });
    }
    search.addEventListener("input", filter);
    onlyV.addEventListener("change", filter);
    table.querySelectorAll("th.sortable").forEach(th => th.addEventListener("click", () => {
      const k = +th.dataset.k, num = th.hasAttribute("data-num");
      const dir = th.dataset.dir === "asc" ? "desc" : "asc";
      table.querySelectorAll("th.sortable").forEach(h => delete h.dataset.dir);
      th.dataset.dir = dir;
      const rows = [...body.rows].sort((a, b) => {
        const av = a.cells[k].textContent.trim(), bv = b.cells[k].textContent.trim();
        const c = num ? (+av || 0) - (+bv || 0) : av.localeCompare(bv);
        return dir === "asc" ? c : -c;
      });
      rows.forEach(r => body.appendChild(r));
    }));
  }

  tableUX();
  // sideways scroll on narrow screens: base.html, for every table
})();
