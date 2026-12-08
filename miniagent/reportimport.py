"""诊断报告附件导入（C05）。

从一种常见导出格式做起（首版：CSV 故障码清单 + JSON 含数据流）：
- CSV（诊断仪通用导出）：表头 时间/控制单元/故障码/描述/状态（容错匹配）；
- JSON：{"vehicle": {...}, "records": [{"ts","ecu","dtc","desc","status",
   "values": [{"name","value","unit"}]}]}；
- 原始附件保留：导入即拷贝到 <workdir>/attachments/，工单记录来源文件名；
- 技师确认后写入：import_to_workorder() 把故障码合并进工单 dtcs、数据流
  逐条写成 measurements（by=确认人），状态推进 in_progress。

设计边界：设备直连（ODB/CAN 实时流）是上一级演化，本模块只做文件导入。
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import time

from . import workorder as _wo

_CSV_COLUMNS = {
    "时间": "ts", "采集时间": "ts", "ts": "ts", "time": "ts",
    "控制单元": "ecu", "ecu": "ecu", "单元": "ecu",
    "故障码": "dtc", "code": "dtc", "dtc": "dtc",
    "描述": "desc", "description": "desc",
    "状态": "status", "status": "status",
}


def parse_report(path: str) -> dict:
    """解析诊断报告 → {source, dtcs, measurements, vehicle}。"""
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise _wo.WorkOrderError(f"报告文件不存在: {path}")
    with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
        head = f.read(4096)
    if path.lower().endswith(".json") or head.lstrip().startswith("{"):
        return _parse_json(path)
    return _parse_csv(path)


def _parse_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    records = data.get("records") or []
    dtcs, measurements = [], []
    for rec in records:
        code = str(rec.get("dtc") or "").strip()
        if code:
            dtcs.append({"ts": str(rec.get("ts") or ""), "ecu": str(rec.get("ecu") or ""),
                         "dtc": code, "desc": str(rec.get("desc") or ""),
                         "status": str(rec.get("status") or "")})
        for v in rec.get("values") or []:
            measurements.append({"name": str(v.get("name") or ""),
                                 "value": str(v.get("value") or ""),
                                 "unit": str(v.get("unit") or ""),
                                 "ecu": str(rec.get("ecu") or ""),
                                 "ts": str(rec.get("ts") or "")})
    return {"source": os.path.basename(path), "dtcs": dtcs,
            "measurements": measurements,
            "vehicle": data.get("vehicle") or {}}


def _parse_csv(path: str) -> dict:
    dtcs = []
    with open(path, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise _wo.WorkOrderError("CSV 缺少表头行")
        cols = {}
        for i, raw in enumerate(reader.fieldnames):
            key = _CSV_COLUMNS.get(str(raw).strip().lower()) or \
                _CSV_COLUMNS.get(str(raw).strip())
            if key:
                cols[key] = raw
        if "dtc" not in cols:
            raise _wo.WorkOrderError(
                f"CSV 表头未识别出故障码列: {reader.fieldnames}")
        for row in reader:
            code = str(row.get(cols["dtc"]) or "").strip()
            if not code:
                continue
            dtcs.append({
                "ts": str(row.get(cols.get("ts", "")) or "").strip(),
                "ecu": str(row.get(cols.get("ecu", "")) or "").strip(),
                "dtc": code,
                "desc": str(row.get(cols.get("desc", "")) or "").strip(),
                "status": str(row.get(cols.get("status", "")) or "").strip(),
            })
    return {"source": os.path.basename(path), "dtcs": dtcs,
            "measurements": [], "vehicle": {}}


def keep_attachment(workdir: str, path: str) -> str:
    """原始附件保留：拷贝进 <workdir>/attachments/（存在则加时间戳防覆盖）。"""
    att_dir = os.path.join(os.path.abspath(workdir), "attachments")
    os.makedirs(att_dir, exist_ok=True)
    dst = os.path.join(att_dir, os.path.basename(path))
    if os.path.exists(dst):
        stem, ext = os.path.splitext(os.path.basename(path))
        dst = os.path.join(att_dir, f"{stem}-{int(time.time())}{ext}")
    shutil.copy2(path, dst)
    return dst


def import_to_workorder(store: _wo.WorkOrderStore, wo_id: str,
                        report_path: str, confirmed_by: str = "") -> dict:
    """解析 + 保留附件 + 技师确认后写入工单（dtcs 合并、数据流入 measurements）。"""
    parsed = parse_report(report_path)
    order = store.get(wo_id)
    if order is None:
        raise _wo.WorkOrderError(f"工单不存在: {wo_id}")
    kept = keep_attachment(store.workdir, report_path)

    for d in parsed["dtcs"]:
        code = d["dtc"]
        if code not in order["dtcs"]:
            order["dtcs"].append(code)
    store.update(wo_id, {"dtcs": order["dtcs"]})
    for m in parsed["measurements"]:
        store.add_measurement(wo_id, m["name"], m["value"], m["unit"],
                              conclusion=f"报告导入({parsed['source']})",
                              by=confirmed_by or "报告导入")
    return {"order": store.get(wo_id), "attachment": kept,
            "dtcs_added": [d["dtc"] for d in parsed["dtcs"]],
            "measurements_added": len(parsed["measurements"]),
            "vehicle": parsed["vehicle"]}
