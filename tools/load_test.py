#!/usr/bin/env python3
"""同時湧入的延遲測試（待處理 #19，2026-11-27，筆電 Claude）。

在 VM2 上執行（不改 sender，只借用它的 interface_address）：
    cd ~/v2x-mec-fd && .venv/bin/python /tmp/load_test.py --interface uesimtun0 --cars 1,5,10,20,40,60,77

做法：讀路口 A 事先算好的 states.jsonl.gz（真實 SUMO 車流），依 sim_time 分步。
對每個車數 N，找一段「每一步都至少有 N 台車」的連續時間，每 0.1 秒一步，
把這一步的前 N 台車的 BSM「同時」送出（asyncio，N 條連線），每則量 UE 端來回時間。
  T_total = UE 收到回應 − UE 送出（VM2 同一個時鐘）
  T2、T3 = MEC 回應裡帶的時間戳相減（VM1 同一個時鐘）
  其他 = T_total − T2 − T3：5G 來回 + Kong + MEC 排隊等前一則處理完
--mode spread：同一步的 N 則平均分散在 0.1 秒內送（較接近真實：每台車各自的時間點）。
"""
from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import statistics
import sys
import time
import uuid

sys.path.insert(0, ".")
import httpx
from ue.sumo_ue_sender import interface_address


def load_steps(path: str, max_steps: int = 20000):
    steps, cur, batch = [], None, []
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for raw in fh:
            rec = json.loads(raw)
            t = rec["sim_time"]
            if cur is not None and t != cur:
                steps.append(batch)
                batch = []
                if len(steps) >= max_steps:
                    break
            cur = t
            batch.append(rec)
    return steps


def find_run(steps, n: int, length: int, start_after: int):
    """找 length 步連續、每步至少 n 台車的區段；找不到就回傳 None。"""
    run = 0
    for i in range(start_after, len(steps)):
        run = run + 1 if len(steps[i]) >= n else 0
        if run == length:
            return i - length + 1
    return None


async def send(client, url, rec, out):
    rec = dict(rec, msg_id=str(uuid.uuid4()), intersection="A")
    rec["ts_ue"] = t0 = time.time()
    try:
        r = await client.post(url, json=rec)
        t_back = time.time()
        r.raise_for_status()
        b = r.json()
        out.append({
            "t_total": (t_back - t0) * 1000,
            "t2": (b["ts_window_ready"] - b["ts_recv"]) * 1000,
            "t3": (b["ts_infer_done"] - b["ts_window_ready"]) * 1000,
        })
    except Exception as e:
        out.append({"error": f"{type(e).__name__}: {e}"})


def pct(v, q):
    v = sorted(v)
    return v[min(len(v) - 1, int(len(v) * q))]


async def run_n(client, url, steps, start, n, length, mode, step_len):
    out: list[dict] = []
    t_next = time.monotonic()
    for k in range(length):
        batch = sorted(steps[start + k], key=lambda r: r["vehicle_id"])[:n]
        now = time.monotonic()
        if t_next > now:
            await asyncio.sleep(t_next - now)
        t_next = max(t_next, time.monotonic()) + step_len
        if mode == "burst":
            await asyncio.gather(*(send(client, url, r, out) for r in batch))
        else:
            gap = step_len / len(batch)
            tasks = []
            for i, r in enumerate(batch):
                tasks.append(asyncio.create_task(send(client, url, r, out)))
                if i < len(batch) - 1:
                    await asyncio.sleep(gap)
            await asyncio.gather(*tasks)
    ok = [o for o in out if "error" not in o]
    tt = [o["t_total"] for o in ok]
    t3 = [o["t3"] for o in ok]
    t23 = [o["t2"] + o["t3"] for o in ok]
    rest = [o["t_total"] - o["t2"] - o["t3"] for o in ok]
    return {
        "cars": n, "mode": mode, "sent": len(out), "errors": len(out) - len(ok),
        "per_s": round(len(out) / (length * step_len)),
        "t_total_p50": round(statistics.median(tt), 2), "t_total_p95": round(pct(tt, .95), 2),
        "t_total_p99": round(pct(tt, .99), 2), "t_total_max": round(max(tt), 2),
        "t3_p50": round(statistics.median(t3), 3), "t3_p95": round(pct(t3, .95), 3),
        "mec_p50": round(statistics.median(t23), 3),
        "rest_p50": round(statistics.median(rest), 2), "rest_p95": round(pct(rest, .95), 2),
        "errors_sample": [o["error"] for o in out if "error" in o][:2],
    }


def worker(k, nproc, n, start, length, mode, url, ip, t_start, q):
    """第 k 個程式：只送這一步裡第 k、k+nproc、… 台車；所有程式在 t_start 同時開始。"""
    async def go():
        transport = httpx.AsyncHTTPTransport(local_address=ip)
        limits = httpx.Limits(max_connections=200, max_keepalive_connections=200)
        async with httpx.AsyncClient(transport=transport, limits=limits, timeout=10.0) as client:
            mine = lambda b: sorted(b, key=lambda r: r["vehicle_id"])[:n][k::nproc]
            await asyncio.gather(*(send(client, url, r, []) for r in mine(STEPS[start])))  # 暖身
            out: list[dict] = []
            await asyncio.sleep(max(0.0, t_start - time.time()))
            t_next = time.monotonic()
            for i in range(length):
                batch = mine(STEPS[start + i])
                now = time.monotonic()
                if t_next > now:
                    await asyncio.sleep(t_next - now)
                t_next = max(t_next, time.monotonic()) + 0.1
                if not batch:
                    continue
                if mode == "burst":
                    await asyncio.gather(*(send(client, url, r, out) for r in batch))
                else:   # spread：這個程式負責的車在 0.1 秒內平均錯開送（各程式再錯開一點）
                    gap = 0.1 / len(batch)
                    await asyncio.sleep(gap * k / nproc)
                    tasks = []
                    for j, r in enumerate(batch):
                        tasks.append(asyncio.create_task(send(client, url, r, out)))
                        if j < len(batch) - 1:
                            await asyncio.sleep(gap)
                    await asyncio.gather(*tasks)
            return out
    q.put(asyncio.run(go()))


STEPS: list = []


def summarize(n, mode, nproc, out, length):
    ok = [o for o in out if "error" not in o]
    tt = [o["t_total"] for o in ok]
    t3 = [o["t3"] for o in ok]
    t23 = [o["t2"] + o["t3"] for o in ok]
    rest = [o["t_total"] - o["t2"] - o["t3"] for o in ok]
    return {
        "cars": n, "mode": mode, "procs": nproc, "sent": len(out), "errors": len(out) - len(ok),
        "per_s": round(len(out) / (length * 0.1)),
        "t_total_p50": round(statistics.median(tt), 2), "t_total_p95": round(pct(tt, .95), 2),
        "t_total_p99": round(pct(tt, .99), 2), "t_total_max": round(max(tt), 2),
        "t3_p50": round(statistics.median(t3), 3), "t3_p95": round(pct(t3, .95), 3),
        "mec_p50": round(statistics.median(t23), 3), "mec_p95": round(pct(t23, .95), 3),
        "rest_p50": round(statistics.median(rest), 2), "rest_p95": round(pct(rest, .95), 2),
    }


def main_mp(a):
    import multiprocessing as mp
    global STEPS
    STEPS = load_steps(a.states, max_steps=2500)
    length = int(a.seconds / 0.1)
    ip = interface_address(a.interface)
    print(f"{len(STEPS)} 步，每步最多 {max(len(s) for s in STEPS)} 台；{a.procs} 個程式一起送", flush=True)
    ctx = mp.get_context("fork")
    for n in [int(x) for x in a.cars.split(",")]:
        start = find_run(STEPS, n, length, 0)
        if start is None:
            print(f"N={n}：找不到區段，略過", flush=True)
            continue
        nproc = min(a.procs, n)
        q = ctx.Queue()
        t_start = time.time() + 2.0
        ps = [ctx.Process(target=worker, args=(k, nproc, n, start, length, a.mode, a.url, ip, t_start, q))
              for k in range(nproc)]
        for p in ps:
            p.start()
        out = []
        for _ in ps:
            out += q.get()
        for p in ps:
            p.join()
        res = summarize(n, a.mode, nproc, out, length)
        res["sim_start"] = STEPS[start][0]["sim_time"]
        print(json.dumps(res, ensure_ascii=False), flush=True)
        with open(a.out, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(res, ensure_ascii=False) + "\n")
        time.sleep(12)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--procs", type=int, default=0, help="大於 0：用多個程式一起送（避免發送端自己變瓶頸）")
    ap.add_argument("--interface", default="uesimtun0")
    ap.add_argument("--url", default="http://172.16.6.100/mec/v2x/a/bsm")
    ap.add_argument("--states", default="sumo/intersection_a/states.jsonl.gz")
    ap.add_argument("--cars", default="1,5,10,20,40,60,77")
    ap.add_argument("--seconds", type=float, default=20)
    ap.add_argument("--mode", choices=["burst", "spread"], default="burst")
    ap.add_argument("--out", default="/tmp/load_test.jsonl")
    a = ap.parse_args()
    if a.procs > 0:
        return main_mp(a)
    step_len = 0.1
    length = int(a.seconds / step_len)
    print("讀取 states …", flush=True)
    steps = load_steps(a.states)
    print(f"{len(steps)} 步，每步最多 {max(len(s) for s in steps)} 台", flush=True)
    ip = interface_address(a.interface)
    transport = httpx.AsyncHTTPTransport(local_address=ip)
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=200)
    async with httpx.AsyncClient(transport=transport, limits=limits, timeout=10.0) as client:
        start_after = 0
        for n in [int(x) for x in a.cars.split(",")]:
            start = find_run(steps, n, length, 0)
            if start is None:
                print(f"N={n}：找不到連續 {length} 步都有 {n} 台車的區段，略過", flush=True)
                continue
            # 暖身：先開好連線，不計入
            await asyncio.gather(*(send(client, a.url, r, []) for r in steps[start][:n]))
            await asyncio.sleep(0.5)
            res = await run_n(client, a.url, steps, start, n, length, a.mode, step_len)
            res["sim_start"] = steps[start][0]["sim_time"]
            print(json.dumps(res, ensure_ascii=False), flush=True)
            with open(a.out, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(res, ensure_ascii=False) + "\n")
            await asyncio.sleep(12)   # 讓 MEC 的視窗 TTL（10 秒）清掉上一段的車


if __name__ == "__main__":
    asyncio.run(main())
