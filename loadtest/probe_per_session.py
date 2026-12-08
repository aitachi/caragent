# -*- coding: utf-8 -*-
"""针对性取证：恢复会话（带 session_id）时的 per_session 409 实时证明。

流程：u090 提交任务A（新会话）→ 完成后取其 session_id → 以该会话提交任务B
（应受理）→ 在 B 运行窗口内以同会话提交任务C → 断言 C 收到 409 per_session。
"""
import json
import os
import ssl
import time
import uuid
import urllib.error
import urllib.request

BASE = os.environ.get("CARAGENT_PROBE_BASE", "https://43.138.254.6")
HOST = "lt.caragent.local"
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
TOK = {"X-User": "u090", "X-Token": "tok090x"}


def call(path, body=None, timeout=20):
    req = urllib.request.Request(BASE + path,
                                 data=json.dumps(body).encode() if body else None,
                                 method="POST" if body is not None else "GET")
    req.add_header("Host", HOST)
    for k, v in TOK.items():
        req.add_header(k, v)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def wait_terminal(rid):
    for _ in range(120):
        code, d = call(f"/api/run/{rid}")
        if d.get("status") in ("done", "error", "cancelled"):
            return d
        time.sleep(0.2)
    return {}


prefix = "probe-" + uuid.uuid4().hex
code_a, a = call("/api/run", {"text": "探针A：建立会话",
                              "request_id": prefix + "-a"})
sid = a.get("session_id", "")
final_a = wait_terminal(a.get("run_id", ""))
if not sid:
    sid = final_a.get("session_id", "")
print("A:", code_a, "sid=", sid, "final=", final_a.get("status"))

code_b, b = call("/api/run", {"text": "探针B：恢复会话运行",
                              "session_id": sid,
                              "request_id": prefix + "-b"})
print("B:", code_b, b.get("status"))

code_c, c = call("/api/run", {"text": "探针C：同会话二连击应 409",
                              "session_id": sid,
                              "request_id": prefix + "-c"})
print("C:", code_c, "reason=", c.get("reason"), "err=", c.get("error", "")[:60])
final_b = wait_terminal(b.get("run_id", ""))
print("B final:", final_b.get("status"), "| result:", (final_b.get("result") or "")[:50])
ok = (code_a == 200 and bool(sid) and final_a.get("status") == "done"
      and code_b == 200 and final_b.get("status") == "done"
      and final_a.get("turn") == 1 and final_b.get("turn") == 2
      and final_b.get("session_id") == sid and code_c == 409
      and c.get("reason") == "per_session")
print("PROBE-VERDICT:", "PASS" if ok else "FAIL")
raise SystemExit(0 if ok else 1)
