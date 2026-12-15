"""车辆档案与结构化工单（C02）+ 复核/案例回流（C04/C06 的数据层）。

三对象分离：Vehicle（车辆档案）→ WorkOrder（一次维修案件）→ 会话（web 层
的 session，挂靠在工单上）。一张工单可经历多次会话，一辆车可有多张工单。

工单字段（验收：另一位技师接班后能直接看出查过什么、还缺什么）：
- 车辆：vehicle_id（关联档案）、车型、年款、动力配置、里程
- 接车：客户原话、故障发生条件、故障码列表
- 过程：检测结果（项目/数值/单位/结论/操作人/时间）、候选原因
- 收尾：证实原因、维修动作、复测结果、复发记录（C06）
- 状态机：open → in_progress → pending_review → resolved → closed
  （pending_review = 诊断追问判定需人工复核 / 资料冲突，C04）

存储：单 workdir 一个 JSON 目录（.miniagent/workorders/），追加式审计行
写 .miniagent/workorders/audit.jsonl。文件围栏由路径拼接保证（不走
sandbox.guard_path，因为这是宿主数据层而非模型工具直写）。
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid

STATUS_OPEN = "open"
STATUS_IN_PROGRESS = "in_progress"
STATUS_PENDING_REVIEW = "pending_review"
STATUS_RESOLVED = "resolved"
STATUS_CLOSED = "closed"

ALLOWED_TRANSITIONS = {
    STATUS_OPEN: {STATUS_IN_PROGRESS, STATUS_CLOSED},
    STATUS_IN_PROGRESS: {STATUS_PENDING_REVIEW, STATUS_RESOLVED, STATUS_CLOSED},
    STATUS_PENDING_REVIEW: {STATUS_IN_PROGRESS, STATUS_RESOLVED, STATUS_CLOSED},
    STATUS_RESOLVED: {STATUS_CLOSED},
    STATUS_CLOSED: set(),
}

# 建单必填（缺项=接车信息不完整，诊断追问会点名要）。
# 车型/年款允许后补——它们是完备性检查的第一优先追问项（手册适配前提）。
REQUIRED_INTAKE = ("customer_desc",)

# 诊断信息完备性（C04）：客户描述/故障条件/故障码或现象/实测值/候选原因
COMPLETENESS_FIELDS = (
    ("customer_desc", "客户原话（故障现象的第一手描述）"),
    ("fault_conditions", "故障发生条件（冷车/热车/车速/工况等）"),
    ("dtcs", "故障码或具体现象（读码记录或稳定复现描述）"),
    ("measurements", "实测值（至少一项检测结果，含数值与单位）"),
    ("candidates", "候选原因（列出并标注排除依据；没有则写待排查）"),
)

# 安全关键关键词（客户描述/故障条件命中 → 结单必须人工签审，D 系在
# close_with_case 数据层强制——Agent 一致同意也不能代签）
SAFETY_KEYWORDS = (
    "制动", "刹车", "ABS", "气囊", "安全气囊", "SRS", "安全带预紧",
    "转向卡", "转向异响", "方向失控", "失控", "跑偏",
    "高压", "动力电池", "热失控", "冒烟", "焦糊", "焦味", "自燃", "漏电",
    "加速失控", "动力丢失",
)


def needs_review(order: dict) -> tuple[bool, str]:
    """安全关键判定：命中关键词 → (True, 原因)。"""
    blob = " ".join([
        str(order.get("customer_desc") or ""),
        str(order.get("fault_conditions") or ""),
        " ".join(str(d) for d in (order.get("dtcs") or [])),
    ])
    hits = [kw for kw in SAFETY_KEYWORDS if kw in blob]
    if hits:
        return True, f"涉及安全关键项: {'、'.join(hits[:6])}——诊断结论需持证技师复核后执行"
    return False, ""


class WorkOrderError(Exception):
    pass


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def new_workorder_id() -> str:
    return "WO-" + uuid.uuid4().hex[:8].upper()


class WorkOrderStore:
    """单 workdir 的车辆 + 工单 + 案例库存储。"""

    def __init__(self, workdir: str):
        self.workdir = os.path.abspath(workdir)
        self.base = os.path.join(self.workdir, ".miniagent", "workorders")
        self.orders_dir = os.path.join(self.base, "orders")
        self.vehicles_path = os.path.join(self.base, "vehicles.json")
        self.cases_path = os.path.join(self.base, "cases.jsonl")
        self.audit_path = os.path.join(self.base, "audit.jsonl")
        os.makedirs(self.orders_dir, exist_ok=True)

    # ---- 基础 ----

    def _audit(self, event: str, **fields) -> None:
        rec = {"ts": _now(), "event": event, **fields}
        try:
            with open(self.audit_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _order_path(self, wo_id: str) -> str:
        if not re.fullmatch(r"WO-[0-9A-F]{8}", wo_id):
            raise WorkOrderError(f"非法工单号: {wo_id!r}")
        return os.path.join(self.orders_dir, wo_id + ".json")

    # ---- 车辆档案 ----

    def _load_vehicles(self) -> dict:
        try:
            with open(self.vehicles_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            return {}

    def upsert_vehicle(self, vehicle: dict) -> dict:
        for key in ("id", "model"):
            if not str(vehicle.get(key) or "").strip():
                raise WorkOrderError(f"车辆档案缺少必填字段 {key!r}")
        vid = str(vehicle["id"]).strip()
        vehicles = self._load_vehicles()
        rec = vehicles.get(vid) or {"id": vid, "created": _now()}
        rec.update({k: v for k, v in vehicle.items() if v not in (None, "")})
        rec["updated"] = _now()
        vehicles[vid] = rec
        tmp = self.vehicles_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(vehicles, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.vehicles_path)
        self._audit("vehicle_upserted", vehicle_id=vid, model=rec.get("model"))
        return rec

    def get_vehicle(self, vid: str) -> dict | None:
        return self._load_vehicles().get(vid)

    def list_vehicles(self) -> list[dict]:
        return sorted(self._load_vehicles().values(),
                      key=lambda v: v.get("updated", ""))

    # ---- 工单 ----

    def create_work_order(self, fields: dict) -> dict:
        missing = [k for k in REQUIRED_INTAKE
                   if not str(fields.get(k) or "").strip()]
        if missing:
            raise WorkOrderError(f"建单缺少必填字段: {', '.join(missing)}")
        wo_id = new_workorder_id()
        order = {
            "id": wo_id,
            "status": STATUS_OPEN,
            "created": _now(),
            "updated": _now(),
            "operator": str(fields.get("operator") or "").strip(),
            # 车辆
            "vehicle_id": str(fields.get("vehicle_id") or "").strip(),
            "model": str(fields.get("model") or "").strip(),
            "year": fields.get("year"),
            "powertrain": str(fields.get("powertrain") or "").strip(),
            "mileage_km": fields.get("mileage_km"),
            # 接车
            "customer_desc": str(fields.get("customer_desc") or "").strip(),
            "fault_conditions": str(fields.get("fault_conditions") or "").strip(),
            "dtcs": list(fields.get("dtcs") or []),
            # 过程
            "measurements": [],
            "candidates": [],
            # 收尾（C06）
            "verified_cause": "",
            "repair_actions": [],
            "retest_result": "",
            "recurrence": "",
            "review_reason": "",
            # 人工签审（D 系：需签审的工单 Agent 不得代签）
            "requires_human_review": False,
            "human_review_reason": "",
            "human_signed_by": "",
            "human_signed_at": "",
        }
        with open(self._order_path(wo_id), "w", encoding="utf-8") as f:
            json.dump(order, f, ensure_ascii=False, indent=1)
        self._audit("workorder_created", workorder=wo_id, model=order["model"],
                    year=order.get("year"))
        return order

    def get(self, wo_id: str) -> dict | None:
        try:
            with open(self._order_path(wo_id), "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, WorkOrderError):
            return None

    def _save(self, order: dict) -> None:
        order["updated"] = _now()
        tmp = self._order_path(order["id"]) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(order, f, ensure_ascii=False, indent=1)
        self._atomic_replace(tmp, self._order_path(order["id"]))

    @staticmethod
    def _atomic_replace(tmp: str, dst: str, tries: int = 5) -> None:
        """Windows 杀软/索引器瞬时占用目标文件时短退避重试
        （POSIX 下 os.replace 即原子替换，重试首轮即成）。"""
        for i in range(tries):
            try:
                os.replace(tmp, dst)
                return
            except PermissionError:
                if i == tries - 1:
                    raise
                time.sleep(0.05 * (i + 1))

    def update(self, wo_id: str, patch: dict,
               allowed: tuple[str, ...] | None = None) -> dict:
        order = self.get(wo_id)
        if order is None:
            raise WorkOrderError(f"工单不存在: {wo_id}")
        editable = allowed or (
            "operator", "vehicle_id", "model", "year", "powertrain", "mileage_km",
            "customer_desc", "fault_conditions", "dtcs", "candidates",
            "verified_cause", "repair_actions", "retest_result", "recurrence")
        for k, v in (patch or {}).items():
            if k in editable and v is not None:
                if order.get(k) != v:
                    order["human_signed_by"] = order["human_signed_at"] = ""
                order[k] = v
        self._save(order)
        self._audit("workorder_updated", workorder=wo_id,
                    fields=sorted(k for k in (patch or {}) if k in editable))
        return order

    def add_measurement(self, wo_id: str, item: str, value: str,
                        unit: str = "", conclusion: str = "",
                        by: str = "") -> dict:
        order = self.get(wo_id)
        if order is None:
            raise WorkOrderError(f"工单不存在: {wo_id}")
        if not str(item).strip() or not str(value).strip():
            raise WorkOrderError("检测结果需要项目名与数值")
        entry = {"ts": _now(), "item": str(item).strip(),
                 "value": str(value).strip(), "unit": str(unit or "").strip(),
                 "conclusion": str(conclusion or "").strip(),
                 "by": str(by or "").strip()}
        order["human_signed_by"] = order["human_signed_at"] = ""
        order["measurements"].append(entry)
        if order["status"] == STATUS_OPEN:
            order["status"] = STATUS_IN_PROGRESS
        self._save(order)
        self._audit("measurement_added", workorder=wo_id, item=entry["item"])
        return order

    def set_status(self, wo_id: str, new_status: str,
                   reason: str = "") -> dict:
        order = self.get(wo_id)
        if order is None:
            raise WorkOrderError(f"工单不存在: {wo_id}")
        if new_status == STATUS_CLOSED:
            raise WorkOrderError("请通过 close_with_case 结单")
        cur = order["status"]
        if new_status not in ALLOWED_TRANSITIONS:
            raise WorkOrderError(f"未知状态: {new_status}")
        if new_status not in ALLOWED_TRANSITIONS[cur]:
            raise WorkOrderError(
                f"非法状态迁移: {cur} → {new_status}"
                f"（允许: {sorted(ALLOWED_TRANSITIONS[cur]) or '无，已终态'}）")
        order["status"] = new_status
        if new_status == STATUS_PENDING_REVIEW:
            order["review_reason"] = str(reason or "待人工复核").strip()
        self._save(order)
        self._audit("workorder_status", workorder=wo_id, status=new_status,
                    reason=reason)
        return order

    def list_orders(self, status: str | None = None,
                    vehicle_id: str | None = None) -> list[dict]:
        out = []
        for fn in sorted(os.listdir(self.orders_dir)):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(self.orders_dir, fn), "r",
                          encoding="utf-8") as f:
                    o = json.load(f)
            except (OSError, json.JSONDecodeError):
                continue
            if status and o.get("status") != status:
                continue
            if vehicle_id and o.get("vehicle_id") != vehicle_id:
                continue
            out.append(o)
        return sorted(out, key=lambda o: o.get("updated", ""), reverse=True)

    def review_queue(self) -> list[dict]:
        return self.list_orders(status=STATUS_PENDING_REVIEW)

    # ---- 案例库（C06）：结单且技师确认后回流 ----

    def close_with_case(self, wo_id: str, verified_cause: str,
                        repair_actions: list[str], retest_result: str,
                        confirmed_by: str) -> dict:
        """结单并（经确认）写入案例库；未证实猜测留在工单不进案例。

        人工签审强制（D 系）：requires_human_review 标志或安全关键关键词
        命中且尚无签审人时，任何主体（含诊断与复核 Agent 一致同意）都被
        拒绝——Agent 不能代签，签审只能来自人工主体
        （duo.human_signoff / API 签审端点）。
        """
        if not str(verified_cause).strip() or not str(retest_result).strip():
            raise WorkOrderError("结单需要证实原因与复测结果（猜测不得回流案例库）")
        order = self.get(wo_id)
        if order is None:
            raise WorkOrderError(f"工单不存在: {wo_id}")
        safety, reason = needs_review(order)
        if ((order.get("requires_human_review") or safety)
                and not str(order.get("human_signed_by") or "").strip()):
            raise WorkOrderError(
                f"工单要求人工签审（{order.get('human_review_reason') or reason or '复核要求'}）："
                "诊断与复核 Agent 一致同意也不能代签——"
                "请人工签审后再结单（duo.human_signoff 或 POST "
                "/api/workorders/{wo}/signoff）")
        if STATUS_CLOSED not in ALLOWED_TRANSITIONS[order["status"]]:
            raise WorkOrderError("非法状态迁移：不能结单")
        order["status"] = STATUS_CLOSED
        order.update({"verified_cause": verified_cause,
                      "repair_actions": list(repair_actions or []),
                      "retest_result": retest_result,
                      "closed_by": str(confirmed_by or "").strip(),
                      "closed": _now()})
        self._save(order)
        self.ensure_case(order)
        return order

    def ensure_case(self, order):
        """Repair the crash window after closing and before creating the case."""
        wo_id = order["id"]
        if order["status"] != STATUS_CLOSED:
            raise WorkOrderError("未结单不可回流")
        if any(c["from_workorder"] == wo_id for c in self.search_cases("")):
            return
        verified_cause = order["verified_cause"]
        repair_actions = order["repair_actions"]
        retest_result = order["retest_result"]
        confirmed_by = order["closed_by"]
        case = {"case_id": "CS-" + uuid.uuid4().hex[:8].upper(),
                "from_workorder": wo_id,
                "model": order.get("model"), "year": order.get("year"),
                "powertrain": order.get("powertrain"),
                "symptom": order.get("customer_desc"),
                "dtcs": order.get("dtcs", []),
                "verified_cause": verified_cause,
                "repair_actions": list(repair_actions or []),
                "retest_result": retest_result,
                "confirmed_by": confirmed_by, "ts": _now()}
        with open(self.cases_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(case, ensure_ascii=False) + "\n")
        self._audit("case_recorded", workorder=wo_id, case=case["case_id"])

    def search_cases(self, keyword: str) -> list[dict]:
        try:
            with open(self.cases_path, "r", encoding="utf-8") as f:
                cases = [json.loads(line) for line in f if line.strip()]
        except (OSError, json.JSONDecodeError):
            return []
        kw = str(keyword or "").strip().lower()
        if not kw:
            return cases
        out = []
        for c in cases:
            blob = json.dumps(c, ensure_ascii=False).lower()
            if kw in blob:
                out.append(c)
        return out
