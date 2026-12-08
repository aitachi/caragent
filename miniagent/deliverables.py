"""交付物生成（C07）：技师版与车主版报告。

- 技师版：保留全部证据——接车记录、故障码、逐条实测值（含操作人/时间）、
  候选与证实原因、维修动作、复测结果；另一位技师可据此复核全程；
- 车主版：只讲「已发现的问题 / 已做的维修 / 仍待确认的事项」，不堆术语、
  不下未证实结论；
- 落盘 <workdir>/deliverables/<工单号>-technician.md 与 -owner.md。

门店管理系统对接是上一级演化：先稳定字段与审核，再接 DMS/库存/报价。
"""
from __future__ import annotations

import os
import time

from . import workorder as _wo
from . import repair as _repair


def _fmt_vehicle(order: dict) -> str:
    return (f"{order.get('model') or '?'} {order.get('year') or '?'}款 "
            f"{order.get('powertrain') or ''} · 里程 "
            f"{order.get('mileage_km') or '?'} km").strip()


def technician_report(store: _wo.WorkOrderStore, wo_id: str) -> str:
    order = store.get(wo_id)
    if order is None:
        raise _wo.WorkOrderError(f"工单不存在: {wo_id}")
    lines = [f"# 维修工单 · 技师版报告", "",
             f"- 工单号: {order['id']} · 状态: {order['status']}",
             f"- 车辆: {_fmt_vehicle(order)}（车辆档案: {order.get('vehicle_id') or '-'}）",
             f"- 生成时间: {time.strftime('%Y-%m-%d %H:%M:%S')}"]
    if order.get("review_reason"):
        lines.append(f"- ⚠ 复核原因: {order['review_reason']}")
    lines += ["", "## 接车记录",
              f"- 客户原话: {order.get('customer_desc') or '-'}",
              f"- 故障条件: {order.get('fault_conditions') or '-'}",
              f"- 故障码: {', '.join(order.get("dtcs") or []) or '-'}"]
    lines += ["", "## 检测记录（证据链）"]
    if order.get("measurements"):
        for m in order["measurements"]:
            lines.append(f"- [{m['ts']}] {m['item']} = {m['value']} {m['unit']}"
                         f"（{m.get('conclusion') or '无结论'}；操作: "
                         f"{m.get('by') or '-'}）")
    else:
        lines.append("-（暂无实测记录）")
    lines += ["", "## 诊断"]
    if order.get("candidates"):
        lines += [f"- 候选原因: {'; '.join(str(c) for c in order['candidates'])}"]
    if order.get("verified_cause"):
        lines.append(f"- 证实原因: {order['verified_cause']}")
    missing = _repair.check_completeness(order)
    if missing:
        lines.append(f"- 待补信息: {'；'.join(label for _, label in missing)}")
    if order.get("repair_actions"):
        lines += ["", "## 维修动作"]
        lines += [f"- {a}" for a in order["repair_actions"]]
    if order.get("retest_result"):
        lines += ["", "## 复测", f"- {order['retest_result']}"]
    if order.get("recurrence"):
        lines += ["", "## 复发记录", f"- {order['recurrence']}"]
    return "\n".join(lines)


def owner_report(store: _wo.WorkOrderStore, wo_id: str) -> str:
    order = store.get(wo_id)
    if order is None:
        raise _wo.WorkOrderError(f"工单不存在: {wo_id}")
    found = []
    if order.get("dtcs"):
        found.append(f"检测到故障码：{'、'.join(order['dtcs'])}")
    if order.get("verified_cause"):
        found.append(f"已确认的故障原因：{order['verified_cause']}")
    lines = [f"# 维修报告（车主版）", "",
             f"车辆：{_fmt_vehicle(order)} · 工单号：{order['id']}", ""]
    lines += ["## 已发现的问题"] + ([f"- {x}" for x in found]
                                    or ["- 本次检查未发现明确故障（部分项目待确认）"])
    if order.get("repair_actions"):
        lines += ["", "## 已进行的维修"] + [f"- {a}" for a in order["repair_actions"]]
    if order.get("retest_result"):
        lines += ["", "## 维修后检查", f"- {order['retest_result']}"]
    missing = [label for _, label in _repair.check_completeness(order)]
    if missing or order["status"] in (_wo.STATUS_OPEN, _wo.STATUS_IN_PROGRESS,
                                      _wo.STATUS_PENDING_REVIEW):
        lines += ["", "## 仍待确认的事项",
                  f"- 还需要补充确认：{'；'.join(missing) if missing else '部分检查项目'}",
                  "- 在确认完成前，不会给出最终结论或更换建议。"]
    return "\n".join(lines)


def generate_reports(store: _wo.WorkOrderStore, wo_id: str) -> dict:
    """生成两版报告并落盘，返回路径。"""
    tech = technician_report(store, wo_id)
    owner = owner_report(store, wo_id)
    outdir = os.path.join(store.workdir, "deliverables")
    os.makedirs(outdir, exist_ok=True)
    tech_path = os.path.join(outdir, f"{wo_id}-technician.md")
    owner_path = os.path.join(outdir, f"{wo_id}-owner.md")
    with open(tech_path, "w", encoding="utf-8") as f:
        f.write(tech)
    with open(owner_path, "w", encoding="utf-8") as f:
        f.write(owner)
    return {"technician": tech_path, "owner": owner_path,
            "technician_text": tech, "owner_text": owner}
