#!/usr/bin/env python3
"""MEC App 記憶體可以放幾台車（Raspberry Pi 5，2026-11-30，筆電 Claude）。

  cd ~/v2x_bench/v2x-mec-fd && ../.venv/bin/python ../bench_memory.py --n 1000

直接用 MEC App 自己的資料結構（mec_app.window 的 WindowStore／NeighborTable，
與 app.py 相同），塞入 N 台「同一時刻都在路口」的車：
  ・每台車：鄰車表一筆狀態 + 2 秒視窗（20 步 × 8 特徵）
  ・車輛位置／速度取路口 A 真實車流（sim_time 1680–2100 s），車號改成唯一
量：
  ・程序記憶體（VmRSS）增加多少 → 每台車約佔多少、2 GB 能放幾台
  ・此時處理一則 BSM 要多久：鄰車搜尋（neighbors_of）＋特徵計算（features.compute），
    這兩步會掃過所有同時刻的車，車越多越慢
每個 N 用獨立程序跑（由 --sweep 呼叫自己），記憶體才量得乾淨。
"""
import argparse, gzip, json, os, statistics, subprocess, sys, time
sys.path.insert(0, ".")


def rss_mb():
    for line in open("/proc/self/status"):
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) / 1024
    return float("nan")


def one(n, states, probes):
    import numpy as np
    from mec_app import config
    from mec_app import features as F
    from mec_app.window import WindowStore, NeighborTable
    from training.build_dataset import bsm_record

    cfg = config.load()
    node_cfg = config.node("a")
    signalized = bool(cfg["sumo"]["scenarios"][node_cfg["scenario"]]["signalized"])
    geom = F.Geometry.load("a")

    pool = []
    with gzip.open(states, "rt", encoding="utf-8") as fh:
        for line in fh:
            pool.append(json.loads(line))
            if len(pool) >= 20000:
                break

    base = rss_mb()
    W, NB = WindowStore(), NeighborTable()
    now = time.time()
    rng = np.random.default_rng(0)
    egos = []
    for i in range(n):
        r = pool[i % len(pool)]
        msg = bsm_record(vehicle_id=f"v{i}", inter="A", sim_time=1800.0,
                         x=r["position"]["x"], y=r["position"]["y"], speed=r["speed"],
                         accel=r["accel"], heading=r["heading"], lane_id=r["lane_id"],
                         signal_phase=r["signal_phase"], length=r.get("length", 5.0))
        ego = F.VehicleState.from_bsm(msg)
        NB.update(ego, now=now)
        W.push(ego.vehicle_id, rng.random(8).astype(np.float32), now=now)
        if i < probes:
            egos.append(ego)
    after = rss_mb()

    nb_ms, comp_ms = [], []
    for ego in egos:
        t0 = time.perf_counter()
        nbrs = NB.neighbors_of(ego)
        t1 = time.perf_counter()
        F.compute(ego, nbrs, geom, signalized, cfg)
        t2 = time.perf_counter()
        nb_ms.append((t1 - t0) * 1000)
        comp_ms.append((t2 - t1) * 1000)
    return {"n": n, "tracked": len(W), "rss_base_mb": round(base, 1), "rss_after_mb": round(after, 1),
            "added_mb": round(after - base, 2),
            "kb_per_vehicle": round((after - base) * 1024 / n, 2) if n else None,
            "neighbors_ms_p50": round(statistics.median(nb_ms), 3),
            "features_ms_p50": round(statistics.median(comp_ms), 3),
            "per_bsm_ms_p50": round(statistics.median([a + b for a, b in zip(nb_ms, comp_ms)]), 3)}


ap = argparse.ArgumentParser()
ap.add_argument("--n", type=int, default=0)
ap.add_argument("--sweep", default="")
ap.add_argument("--states", default="../states_a_1680_2100.jsonl.gz")
ap.add_argument("--probes", type=int, default=30)
ap.add_argument("--out", default="../result_memory.jsonl")
a = ap.parse_args()

if a.sweep:
    open(a.out, "w").close()
    for n in [int(x) for x in a.sweep.split(",")]:
        r = subprocess.run([sys.executable, __file__, "--n", str(n), "--states", a.states,
                            "--probes", str(a.probes)], capture_output=True, text=True)
        line = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else json.dumps({"n": n, "error": r.stderr[-300:]})
        print(line, flush=True)
        open(a.out, "a").write(line + "\n")
        total = int(open("/proc/meminfo").readline().split()[1]) / 1024
        if r.returncode != 0:
            break
else:
    print(json.dumps(one(a.n, a.states, a.probes), ensure_ascii=False))
