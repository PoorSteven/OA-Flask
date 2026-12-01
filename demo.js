(function () {
  function getFieldText(fieldMark) {
    var wf = window.WfForm;
    if (!wf || !fieldMark) return "";
    var val = wf.getFieldValue ? wf.getFieldValue(fieldMark) : "";
    var browserName = wf.getBrowserShowName ? wf.getBrowserShowName(fieldMark) : "";
    var selectName = wf.getSelectShowName ? wf.getSelectShowName(fieldMark) : "";
    // 浏览框/选择框优先取显示名称，无显示名称时回退原字段值
    if (browserName !== undefined && browserName !== null && String(browserName).trim() !== "") {
      return String(browserName).trim();
    }
    if (selectName !== undefined && selectName !== null && String(selectName).trim() !== "") {
      return String(selectName).trim();
    }
    return val !== undefined && val !== null ? String(val).trim() : "";
  }
  function buildMainFields(wf) {
    var colMap = [
      { label: "流程编号", col: "lcbh" },
      { label: "申请单位", col: "sqdw" },
      { label: "申请部门", col: "sqbm" },
      { label: "申请人", col: "sqr" },
      { label: "申请日期", col: "sqrq" },
      { label: "客户名称", col: "khmc" },
      { label: "物资出厂理由", col: "wzccly" },
      { label: "销售合同号", col: "xshth" },
      { label: "车牌号码", col: "cphm" },
      { label: "备注", col: "bz" }
    ];
    var result = {};
    colMap.forEach(function (item) {
      var mark = wf.convertFieldNameToId ? wf.convertFieldNameToId(item.col, "main", true) : "";
      result[item.label] = mark ? getFieldText(mark) : "";
    });
    return result;
  }
  function buildDetailRows(wf) {
    var detailRows = [];
    if (!wf.getDetailAllRowIndexStr || !wf.convertFieldNameToId) {
      return detailRows;
    }
    var rowIndexStr = wf.getDetailAllRowIndexStr("detail_1") || "";
    var rowIndexes = rowIndexStr.split(",").filter(function (idx) {
      return idx !== "";
    });
    var dtCols = [
      { label: "物资名称", col: "wzmc" },
      { label: "规格型号", col: "ggxh" },
      { label: "单位", col: "dw" },
      { label: "数量", col: "sl" },
      { label: "单价（元）", col: "djy" },
      { label: "金额（元）", col: "jey" },
      { label: "备注", col: "bz" }
    ];
    var baseMarks = {};
    dtCols.forEach(function (c) {
      baseMarks[c.col] = wf.convertFieldNameToId(c.col, "detail_1", true);
    });
    rowIndexes.forEach(function (rowIdx, i) {
      var rowObj = { "序号": i + 1 };
      dtCols.forEach(function (c) {
        var baseMark = baseMarks[c.col];
        var cellMark = baseMark ? baseMark + "_" + rowIdx : "";
        rowObj[c.label] = cellMark ? getFieldText(cellMark) : "";
      });
      detailRows.push(rowObj);
    });
    return detailRows;
  }
  function executePush() {
    var wf = window.WfForm;
    if (!wf) {
      console.warn("[出厂H5推送] window.WfForm 未就绪");
      return;
    }
    var baseInfo = wf.getBaseInfo ? wf.getBaseInfo() : {};
    var requestid = baseInfo.requestid ? String(baseInfo.requestid).trim() : "";
    if (!requestid) {
      console.warn("[出厂H5推送] requestid 为空，跳过推送");
      return;
    }
    
    var payload = {
      requestid: requestid,
      mainFields: buildMainFields(wf),
      detailRows: buildDetailRows(wf)
    };
    console.log("[出厂H5推送] payload=>", JSON.stringify(payload));
    fetch("http://192.168.65.225:5000/api/exit-permit/push-build", {
      method: "POST",
      headers: {
        "Content-Type": "application/json"
      },
      body: JSON.stringify(payload)
    })
      .then(function (resp) {
        if (!resp.ok) {
          throw new Error("HTTP 状态码: " + resp.status);
        }
        return resp.json();
      })
      .then(function (data) {
        console.log("[出厂H5推送] 生成成功:", data);
      })
      .catch(function (err) {
        console.error("[出厂H5推送] 推送失败:", err);
      });
  }
  // 自执行：等待 WfForm 及表单渲染完成后执行
  function initAutoRun() {
    if (window.WfForm && typeof window.WfForm.getBaseInfo === "function") {
      setTimeout(executePush, 300);
    } else {
      setTimeout(initAutoRun, 200);
    }
  }
  if (document.readyState === "complete" || document.readyState === "interactive") {
    initAutoRun();
  } else {
    document.addEventListener("DOMContentLoaded", initAutoRun);
  }
})();