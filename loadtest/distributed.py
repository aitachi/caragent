"""External HTTPS load generator. Gate submissions on N authenticated live SSE streams."""

import argparse
import asyncio
from datetime import datetime
import json
import math
from pathlib import Path
import time
import uuid
import aiohttp


def elapsed(a, b):
    return (
        datetime.fromisoformat(b) - datetime.fromisoformat(a)
    ).total_seconds() * 1000


def percentiles(values):
    a = sorted(values)
    return (
        {
            f"p{p}": round(a[max(0, math.ceil(len(a) * p / 100) - 1)], 2)
            for p in (50, 95, 99)
        }
        if a
        else {}
    )


async def wave(client, base, users, n, rep):
    gate = asyncio.Event()
    all_ready = asyncio.Event()
    ready = 0
    sem = asyncio.Semaphore(30)
    run_tag = uuid.uuid4().hex
    rows = []

    async def one(i):
        nonlocal ready
        name, token, _ = users[i].split(":")
        h = {"X-User": name, "X-Token": token}
        result = {"user": name}
        try:
            async with sem:
                async with client.post(base + "/api/new_session", headers=h) as resp:
                    resp.raise_for_status()
                    sid = (await resp.json())["session_id"]
            async with client.get(
                base + f"/api/sessions/{sid}/stream", headers=h
            ) as stream:
                stream.raise_for_status()
                assert await stream.content.readline() == b": online\n"
                ready += 1
                if ready == n:
                    all_ready.set()
                await gate.wait()
                t = time.monotonic()
                key = f"{run_tag}-{i}"
                body = {
                    "session_id": sid,
                    "text": "工单接口容量核验 " + key,
                    "request_id": key,
                }
                async with client.post(base + "/api/run", headers=h, json=body) as resp:
                    result["http"] = resp.status
                    resp.raise_for_status()
                    run = await resp.json()
                    result["submit_ms"] = (time.monotonic() - t) * 1000
                sequence = []
                saw_task = False
                async for raw in stream.content:
                    if raw.startswith(b"id: "):
                        sequence.append(int(raw[4:]))
                    if raw.startswith(b"data: "):
                        ev = json.loads(raw[6:])
                        if ev["type"] == "session_start":
                            assert (
                                ev["session_id"] == sid and ev["task"] == body["text"]
                            )
                            saw_task = True
                        if ev["type"] == "end":
                            assert (
                                ev["status"] == "done"
                                and saw_task
                                and ev["session_id"] == sid
                            )
                            break
                else:
                    raise ValueError("missing SSE end")
                assert sequence == sorted(set(sequence))
                finish = time.monotonic()
                async with client.get(
                    base + "/api/run/" + run["run_id"], headers=h
                ) as resp:
                    resp.raise_for_status()
                    r = await resp.json()
                assert (
                    r["session_id"] == sid
                    and r["owner"] == name
                    and r["status"] == "done"
                    and r["attempts"] == 1
                )
                result.update(
                    session=sid,
                    run=run["run_id"],
                    events=len(sequence),
                    end_ms=(finish - t) * 1000,
                    queue_ms=elapsed(r["created"], r["started"]),
                    execution_ms=elapsed(r["started"], r["finished"]),
                    completed_at=finish,
                )
        except Exception as exc:
            result["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        rows.append(result)

    jobs = [asyncio.create_task(one(i)) for i in range(n)]
    try:
        await asyncio.wait_for(all_ready.wait(), 90)
        start = time.monotonic()
        gate.set()
        await asyncio.wait_for(asyncio.gather(*jobs), 150)
    finally:
        for j in jobs:
            j.cancel()
    good = [r for r in rows if "error" not in r]
    wall = max([r["completed_at"] - start for r in good] or [0])
    for r in good:
        del r["completed_at"]
    assert (
        len({r["session"] for r in good}) == len({r["run"] for r in good}) == len(good)
    )
    return dict(
        n=n,
        rep=rep,
        online=ready,
        ok=len(good),
        errors=n - len(good),
        wall_s=wall,
        throughput=len(good) / wall if wall else 0,
        rows=rows,
    )


async def main(args):
    users = Path(args.users).read_text().strip().split(";")
    async with aiohttp.ClientSession(
        headers={"Host": args.host},
        connector=aiohttp.TCPConnector(limit=0),
        timeout=aiohttp.ClientTimeout(total=240),
    ) as client:
        for rep in range(args.repeats):
            for n in args.levels:
                r = await wave(client, args.base, users, n, rep + 1)
                with Path(args.output).open("a") as f:
                    print(json.dumps(r), file=f)
                print(
                    n,
                    rep + 1,
                    r["ok"],
                    r["errors"],
                    round(r["throughput"], 2),
                    flush=True,
                )
                assert not r["errors"], [e for e in r["rows"] if "error" in e][:2]


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--base", required=True)
    p.add_argument("--host", required=True)
    p.add_argument("--users", required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--levels", type=int, nargs="+", default=[100, 200, 500])
    p.add_argument("--repeats", type=int, default=3)
    asyncio.run(main(p.parse_args()))
