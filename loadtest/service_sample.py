"""Sample whole-host CPU, memory and database queue depth during a controlled run."""

from pathlib import Path
import json
import sys
import time
from production.state import pool, fetch


def ticks():
    v = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:9]]
    return sum(v), v[3] + v[4]


if __name__ == "__main__":
    start = time.monotonic()
    previous = ticks()
    while time.monotonic() - start < float(sys.argv[1]):
        time.sleep(1)
        total, idle = ticks()
        t, i = previous
        previous = total, idle
        mem = {
            s.split(":")[0]: int(s.split()[1])
            for s in Path("/proc/meminfo").read_text().splitlines()
            if s.startswith(("MemTotal:", "MemAvailable:"))
        }
        with pool().connection() as c:
            r = fetch(
                c,
                "SELECT count(*) FILTER (WHERE status='queued') AS queued,count(*) FILTER (WHERE status='running') AS running FROM runs WHERE status IN ('queued','running')",
            )
        print(
            json.dumps(
                dict(
                    time=time.time(),
                    cpu_pct=100 * (1 - (idle - i) / (total - t)),
                    used_mib=(mem["MemTotal"] - mem["MemAvailable"]) / 1024,
                    **r,
                )
            ),
            flush=True,
        )
