"""Run two local HTTP clients against a fresh server and verify a drained snapshot."""
import argparse
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("outdir", type=Path)
    parser.add_argument("--queue-size", type=int, default=64)
    options = parser.parse_args()
    out = options.outdir.resolve()
    out.mkdir(parents=True, exist_ok=False)
    os.environ.update(MINIAGENT_WEB_ROOT=str(out / "web"), MINIAGENT_LOADTEST="1",
                      MINIAGENT_WORKERS="8", MINIAGENT_QUEUE_MAXLEN=str(options.queue_size),
                      MINIAGENT_WEB_USERS=";".join(f"u{i:03d}:tok{i:03d}x:operator"
                                                  for i in range(1, 101)),
                      NO_PROXY="127.0.0.1")
    sys.path.insert(0, str(ROOT))
    from miniagent.web import Handler, ThreadingHTTPServer, _SCHED
    class BurstServer(ThreadingHTTPServer):
        request_queue_size = 128
    with BurstServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            args = [sys.executable, str(ROOT / "loadtest/loadtest_client.py"),
                    "--base", f"http://127.0.0.1:{server.server_port}", "--outdir", str(out)]
            clients = [subprocess.Popen(args + ["--tag", tag, "--user-start", str(start)])
                       for tag, start in (("wen02", 1), ("wen03", 51))]
            codes = [client.wait() for client in clients]
            if any(codes) or not _SCHED.wait_idle(timeout=180):
                raise RuntimeError("Load clients or queue drain failed")
        finally:
            server.shutdown()
            thread.join()
    reader = sqlite3.connect(out / "web/state.db")
    dest = sqlite3.connect(out / "server_state.db")
    try:
        reader.backup(dest)
    finally:
        reader.close()
        dest.close()
    shutil.copyfile(out / "web/audit.jsonl", out / "server_audit.jsonl")
    subprocess.run([sys.executable, str(ROOT / "loadtest/verify_evidence.py"), str(out)], check=True)


if __name__ == "__main__":
    main()
