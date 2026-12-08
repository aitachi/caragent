"""Exercise a single persisted session through concurrent submissions and retries."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from loadtest_client import http_json

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(
            MINIAGENT_WORKERS="1",
            MINIAGENT_USER_MAX_RUNS="5",
            MINIAGENT_LOADTEST="1",
            MINIAGENT_WEB_ROOT=tmp,
            NO_PROXY="127.0.0.1",
        )
        from miniagent.web import Handler, ThreadingHTTPServer, _SCHED, _STORE

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"

            def request(path, body=None):
                return http_json(
                    base,
                    "localhost",
                    path,
                    None,
                    "GET" if body is None else "POST",
                    body,
                )

            def submit(key, sid=""):
                return request(
                    "/api/run",
                    {"text": "核验工单", "request_id": key, "session_id": sid},
                )

            def wait(rid, states):
                for _ in range(250):
                    result = request("/api/run/" + rid)["payload"]
                    if result.get("status") in states:
                        return result
                    time.sleep(0.04)
                raise TimeoutError(states)

            try:
                first = submit("initial")["payload"]["run_id"]
                sid = wait(first, {"done"})["session_id"]
                assert _SCHED.wait_idle(5)
                gate = threading.Barrier(4)

                def compete(i):
                    gate.wait()
                    return submit("race-" + str(i), sid)

                with ThreadPoolExecutor(4) as pool:
                    responses = list(pool.map(compete, range(4)))
                assert sorted(r["status"] for r in responses) == [200, 409, 409, 409]
                assert all(
                    r["payload"]["reason"] == "per_session"
                    for r in responses
                    if r["status"] == 409
                )
                winner = next(i for i, r in enumerate(responses) if r["status"] == 200)
                rid = responses[winner]["payload"]["run_id"]
                wait(rid, {"running"})
                assert request("/api/cancel/" + rid, {})["status"] == 200
                assert wait(rid, {"cancelled"})["turn"] == 2
                assert _SCHED.wait_idle(5)
                repeat = submit("race-" + str(winner), sid)["payload"]
                assert (
                    repeat["duplicate"]
                    and repeat["run_id"] == rid
                    and repeat["status"] == "cancelled"
                )
                final = submit("retry-new", sid)["payload"]["run_id"]
                assert wait(final, {"done"})["turn"] == 3
                assert _SCHED.wait_idle(5)
                blocker = submit("hold-worker")["payload"]["run_id"]
                wait(blocker, {"running"})
                queued = submit("queued-cancel", sid)["payload"]["run_id"]
                assert wait(queued, {"queued", "pending"})["turn"] == 4
                conflict = submit("queued-conflict", sid)
                assert (
                    conflict["status"] == 409
                    and conflict["payload"]["reason"] == "per_session"
                )
                assert request("/api/cancel/" + queued, {})["status"] == 200
                assert wait(queued, {"cancelled"})["turn"] == 4
                assert _SCHED.wait_idle(5)
                assert submit("queued-cancel", sid)["payload"]["run_id"] == queued
                retry = submit("after-queued-cancel", sid)["payload"]["run_id"]
                assert wait(retry, {"done"})["turn"] == 5 and _SCHED.wait_idle(5)
                with closing(sqlite3.connect(Path(tmp) / "state.db")) as db:
                    intervals = db.execute(
                        "select r.id,r.status,min(case when type='run.started' then ts end),max(case when type='run.finished' then ts end) from runs r join events e on r.id=e.run_id where r.session_id=? and r.status!='rejected' group by r.id order by 3",
                        (sid,),
                    ).fetchall()
                assert [x[1] for x in intervals] == [
                    "done",
                    "cancelled",
                    "done",
                    "cancelled",
                    "done",
                ]
                assert all(x[2] <= x[3] for x in intervals) and all(
                    a[3] <= b[2] for a, b in zip(intervals, intervals[1:])
                )
                print(
                    json.dumps(
                        {
                            "session": sid,
                            "concurrent_status": [r["status"] for r in responses],
                            "replayed": rid,
                            "queued_cancel_replayed": queued,
                            "intervals": intervals,
                        }
                    )
                )
            finally:
                server.shutdown()
                thread.join()
                _STORE.close()


if __name__ == "__main__":
    main()
