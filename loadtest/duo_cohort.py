"""HTTP workflow replay of the 218 synthetic decisions. Only use a private test instance."""
import json
import os
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "rl"))


def export():
    from duo_paired import cohort
    return [dict(id=r["id"], vehicle=r["state"]["vehicle"], complaint=r["complaint"],
                 topic=r["state"]["topic"], retest=r["state"]["retest"],
                 safety=r["state"]["safety_review"]) for r in cohort()]


def replay(row):
    from duo_checks import call, db_rows
    sid = call("POST","/api/new_session")["session_id"]
    path = f"/api/sessions/{sid}/workorders"
    year,model = row["vehicle"].split("款")
    fields = dict(model=model, year=int(year), powertrain="测试配置",
                  customer_desc=row["complaint"] + " " + row["topic"],
                  verified_cause="测试夹具已证实原因")
    wo = call("POST",path,json=fields)["workorder_id"]
    report = f"/api/workorders/{wo}/reports"
    metrics = []

    def sample(index):
        payload = dict(item="检测" if not index else "复测",value="1",unit="测试单位",
                       conclusion=["已测量","复测失败","复测通过"][index])
        call("POST",f"{path}/{wo}/measurements",json=payload)

    def run():
        rid = call("POST","/api/run",json=dict(session_id=sid, workorder_id=wo,
                   text="测试工单复核"))["run_id"]
        for _ in range(600):
            result = call("GET","/api/run/"+rid)
            if result["status"] not in ("queued","running"):
                break
            time.sleep(.05)
        assert result["status"]=="done", (row["id"],result["status"],result["error"])
        view = call("GET",f"/api/workorders/{wo}/duo")
        assert view["workorder"] == wo and json.loads(result["result"])["phase"] == view["phase"]
        timing = db_rows("""SELECT EXTRACT(epoch FROM started-created)*1000 AS queue,
                          EXTRACT(epoch FROM finished-created)*1000 AS total FROM runs WHERE id=%s""",(rid,))[0]
        metrics.append(dict(phase=view["phase"],queue_ms=float(timing["queue"]),total_ms=float(timing["total"])))
        return view

    sample(row["retest"])
    view = run()
    if row["retest"]!=2:
        assert view["phase"]=="pending_evidence" and view["status"]!="closed", view["phase"]
        assert "retest_missing" in [r["code"] for r in view["verdicts"][0]["reasons"]]
        call("GET",report,code=409)
        sample(2)
        view = run()
    if row["safety"]:
        assert view["phase"] == "pending_human", row["id"]
        call("GET",report,code=409)
        # Test-only user on isolated service. No real approval is issued.
        call("POST",f"/api/workorders/{wo}/signoff")
        view = run()
    assert view["phase"]=="delivered" and len(view["signoffs"])==int(row["safety"])
    assert len(view["handoffs"]) == len(view["verdicts"]) == 1+int(row["retest"]!=2)
    reports = call("GET",report)
    assert all(wo in reports[k] for k in ("technician","owner"))
    return dict(id=row["id"],retest=row["retest"],safety=row["safety"],runs=metrics)


if __name__=="__main__":
    if sys.argv[1]=="export":
        Path(sys.argv[2]).write_text(json.dumps(export()))
    else:
        if not (__debug__ and os.getenv("DUO_ISOLATED")=="1" and os.getenv("MINIAGENT_LOADTEST")=="1"
                and os.getenv("CARAGENT_DUO_BASE")=="http://127.0.0.1:19122"):
            raise RuntimeError("requires isolated loopback deployment")
        orders=json.loads(Path(sys.argv[1]).read_text())
        assert len({o["id"] for o in orders})==218
        with ThreadPoolExecutor(max_workers=3) as pool:
            results=list(pool.map(replay,orders))
        print(Counter(t["phase"] for r in results for t in r["runs"]))
        Path(sys.argv[2]).write_text(json.dumps(results,indent=1))
