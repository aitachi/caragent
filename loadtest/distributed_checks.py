"""Destructive-to-test-workers recovery checks. Run on an idle, isolated benchmark deployment."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import time
import uuid
import requests

BASE = "http://127.0.0.1:19121"


def ctl(op, *names):
    subprocess.run(
        ["sudo", "systemctl", op, *["caragent-" + n for n in names]], check=True
    )


def main(creds, output):
    users = [u.split(":")[:2] for u in Path(creds).read_text().strip().split(";")]

    def call(method, path, code=200, user=0, **kw):
        name, key = users[user]
        r = requests.request(
            method,
            BASE + path,
            headers={"X-User": name, "X-Token": key},
            timeout=10,
            **kw,
        )
        assert r.status_code == code, (path, r.status_code, r.text[:80])
        return r.json()

    def poll(rid, wanted):
        for _ in range(500):
            r = call("GET", "/api/run/" + rid)
            if r["status"] in wanted:
                return r
            time.sleep(0.1)
        raise TimeoutError(wanted)

    def send(sid, text, key=None, **kw):
        return call(
            "POST",
            "/api/run",
            json=dict(session_id=sid, text=text, request_id=key or uuid.uuid4().hex),
            **kw,
        )

    def check(name, condition):
        assert condition, name
        checks.append(name)

    checks = []
    sid = call("POST", "/api/new_session")["session_id"]
    ctl("stop", "dispatch")
    try:
        race = call("POST", "/api/new_session")["session_id"]

        def compete(i):
            name, token = users[0]
            a = requests.post(
                BASE + "/api/run",
                headers={"X-User": name, "X-Token": token},
                json={"session_id": race, "text": str(i)},
                timeout=5,
            )
            return a.status_code, a.json()

        with ThreadPoolExecutor(8) as ex:
            competing = list(ex.map(compete, range(8)))
        check(
            "eight competing keys: one accepted and seven conflicts",
            sorted(x[0] for x in competing) == [200] + [409] * 7,
        )
        winner = next(d["run_id"] for code, d in competing if code == 200)
        call("POST", "/api/cancel/" + winner)
        check(
            "anonymous rejected",
            requests.get(BASE + "/api/sessions", timeout=3).status_code == 401,
        )
        check(
            "viewer cannot inspect global queue",
            call("GET", "/api/queue", 403)["detail"] == "admin required",
        )
        key = uuid.uuid4().hex
        with ThreadPoolExecutor(8) as p:
            rows = list(p.map(lambda _: send(sid, "first", key), range(8)))
        rid = rows[0]["run_id"]
        check(
            "eight atomic idempotent submissions", len({r["run_id"] for r in rows}) == 1
        )
        check("queued during publisher outage", poll(rid, {"queued"})["attempts"] == 0)
        send(sid, "second", code=409)
        send(sid, "changed", key, code=409)
        for path in [
            "/api/run/" + rid,
            "/api/run/" + rid + "/events",
            "/api/stream/" + rid,
            "/api/sessions/" + sid + "/checkpoint",
            "/api/sessions/" + sid + "/stream",
        ]:
            call("GET", path, 404, user=1)
        call("POST", "/api/cancel/" + rid, 404, user=1)
        send(sid, "foreign", user=1, code=404)
        check("owner isolation on seven paths", True)
        check(
            "queued cancellation",
            call("POST", "/api/cancel/" + rid)["status"] == "cancelled",
        )
        check("replay of cancelled request", send(sid, "first", key)["run_id"] == rid)
        next_id = send(sid, "first committed message")["run_id"]
        call("POST", "/api/steer/" + next_id, json={"text": "persistent guidance"})
    finally:
        ctl("start", "dispatch")
    check(
        "publisher recovery and queued guidance",
        poll(next_id, {"done"})["attempts"] == 1,
    )
    cp = lambda: call("GET", "/api/sessions/" + sid + "/checkpoint")
    first = cp()
    check(
        "saved messages and guidance",
        first["turn"] == 1 and "persistent guidance" in json.dumps(first),
    )
    # Duplicate broker delivery after commit cannot rerun tools or advance the turn.
    subprocess.run(
        [
            "sudo",
            "-u",
            "caragentsvc",
            "/opt/caragent-session/venv/bin/python",
            "-c",
            "from production.worker import execute; import sys; execute.delay(sys.argv[1])",
            next_id,
        ],
        cwd="/opt/caragent-session",
        check=True,
    )
    ctl("restart", "api", "worker@1", "worker@2")
    for _ in range(100):
        try:
            if requests.get(BASE + "/health", timeout=1).ok:
                break
        except requests.RequestException:
            pass
        time.sleep(0.1)
    check("checkpoint survives all API/worker restarts", cp() == first)
    rid = send(sid, "cancel this turn")["run_id"]
    poll(rid, {"running"})
    call("POST", "/api/cancel/" + rid)
    check(
        "running cancellation preserves prior checkpoint",
        poll(rid, {"cancelled"})["attempts"] == 1 and cp() == first,
    )
    rid = send(sid, "simulate lost worker")["run_id"]
    poll(rid, {"running"})
    q = (
        "SELECT application_name FROM pg_stat_activity WHERE application_name LIKE 'caragent:"
        + rid
        + ":%'"
    )
    app = subprocess.check_output(
        ["sudo", "-u", "postgres", "psql", "-d", "caragent_sessions", "-Atqc", q],
        text=True,
    ).strip()
    prefix = "caragent:" + rid + ":"
    assert app.startswith(prefix) and app[len(prefix) :].isdigit()
    subprocess.run(["sudo", "kill", "-KILL", app[len(prefix) :]], check=True)
    check(
        "lost child fenced; uncertain effects not replayed",
        poll(rid, {"interrupted"})["attempts"] == 1 and cp() == first,
    )
    rid = send(sid, "second committed message")["run_id"]
    poll(rid, {"done"})
    now = cp()
    contents = [m.get("content") for m in now["messages"] if m.get("role") == "user"]
    check(
        "new-key retry continues correct history",
        now["turn"] == 2
        and "first committed message" in contents
        and "second committed message" in contents
        and "cancel this turn" not in contents,
    )
    ev = call("GET", "/api/run/" + rid + "/events")["events"]
    tail = call("GET", f"/api/run/{rid}/events?after={ev[-2]['id']}")["events"]
    check("event cursor resume", len(tail) == 1 and tail[0]["type"] == "end")
    name, token = users[0]
    r = requests.get(
        BASE + "/api/stream/" + rid,
        headers={"X-User": name, "X-Token": token, "Last-Event-ID": str(ev[-1]["id"])},
        timeout=3,
    )
    check("completed SSE cursor", r.status_code == 204)
    result = dict(session=sid, checks=checks, final_turn=now["turn"])
    Path(output).write_text(json.dumps(result, indent=2) + "\n")
    print(result)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("users")
    p.add_argument("output")
    a = p.parse_args()
    main(a.users, a.output)
