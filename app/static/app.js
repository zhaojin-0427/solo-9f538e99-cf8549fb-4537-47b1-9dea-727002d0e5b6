// 试配页交互：动态增删挡位行 / 转接器行（无框架、渐进增强）。
(function () {
  "use strict";

  function renumberGearRows() {
    var rows = document.querySelectorAll("#gear-rows tr.gear-row");
    rows.forEach(function (row, i) {
      var idx = row.querySelector(".gear-idx");
      if (idx) idx.textContent = String(i + 1);
    });
  }

  function clearRowValues(row) {
    row.querySelectorAll("input").forEach(function (input) {
      // 保留 hidden 的 adapter_id 清空（新行没有已存 id）
      if (input.type === "hidden") {
        input.value = "";
      } else {
        input.value = "";
      }
    });
    var statusCell = row.querySelector(".cell-muted");
    if (statusCell && row.classList.contains("adapter-row")) {
      statusCell.textContent = "新";
    }
    var measCell = row.querySelector(".meas-cell");
    if (measCell) measCell.innerHTML = '<span class="cell-muted">—</span>';
  }

  function cloneRow(tbodySelector, rowSelector) {
    var tbody = document.querySelector(tbodySelector);
    if (!tbody) return null;
    var template = tbody.querySelector(rowSelector);
    if (!template) return null;
    var clone = template.cloneNode(true);
    clone.classList.add("js-cloned");
    clearRowValues(clone);
    tbody.appendChild(clone);
    return clone;
  }

  document.addEventListener("click", function (event) {
    var addGear = event.target.closest(".js-add-gear");
    if (addGear) {
      event.preventDefault();
      var row = cloneRow("#gear-rows", "tr.gear-row");
      if (row) {
        renumberGearRows();
        var firstInput = row.querySelector('input[name="cog_pos"]');
        if (firstInput) firstInput.focus();
      }
      return;
    }

    var addAdapter = event.target.closest(".js-add-adapter");
    if (addAdapter) {
      event.preventDefault();
      var arow = cloneRow("#adapter-rows", "tr.adapter-row");
      if (arow) {
        var nameInput = arow.querySelector('input[name="adapter_name"]');
        if (nameInput) nameInput.focus();
      }
      return;
    }

    var removeBtn = event.target.closest(".js-remove-row");
    if (removeBtn) {
      event.preventDefault();
      var tr = removeBtn.closest("tr");
      var tbody = tr ? tr.parentElement : null;
      if (!tbody) return;
      // 至少保留一行，避免整表为空（服务端也会校验）
      if (tbody.querySelectorAll("tr").length <= 1) {
        tr.querySelectorAll("input").forEach(function (i) { i.value = ""; });
        return;
      }
      tr.remove();
      renumberGearRows();
    }
  });

  // 车辆下拉切换后无需额外处理（表单 onchange 已提交）。
  document.addEventListener("DOMContentLoaded", function () {
    renumberGearRows();
  });
})();
