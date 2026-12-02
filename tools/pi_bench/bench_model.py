#!/usr/bin/env python3
"""Raspberry Pi 5 上量 1D-CNN 推論時間（2026-11-30，筆電 Claude）。

  cd ~/v2x_bench/v2x-mec-fd && ../.venv/bin/python ../bench_model.py --out ../result_model.json

量兩件事（模型 = models/a/current.pt，正式部署的路口 A 模型）：
  1. 單筆推論：1 台車、1×20×8 視窗，torch 執行緒 1／2／4，各 3,000 次
  2. 車數 vs 推論時間：一個 0.1 秒時間步裡有 N 台車
       逐台：N 次 batch=1 推論（MEC App 目前的做法：每則 BSM 各推論一次）
       批次：1 次 batch=N 推論（同一步的車一起算）
     看每一步要花多久、佔 0.1 秒的幾成，推算 Pi 能撐多少台車
"""
import argparse, json, os, platform, statistics, sys, time
sys.path.insert(0, ".")
import torch
from mec_app import model as M


def temp_c():
    try:
        return int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000
    except OSError:
        return None


def freq_mhz():
    try:
        return int(open("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq").read()) // 1000
    except OSError:
        return None


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


def stats(ms):
    return {"n": len(ms), "p50_ms": round(statistics.median(ms), 4), "p95_ms": round(pct(ms, .95), 4),
            "p99_ms": round(pct(ms, .99), 4), "max_ms": round(max(ms), 3), "mean_ms": round(statistics.mean(ms), 4)}


ap = argparse.ArgumentParser()
ap.add_argument("--weights", default="models/a/current.pt")
ap.add_argument("--single-iters", type=int, default=3000)
ap.add_argument("--steps", type=int, default=200, help="每個車數量幾個時間步")
ap.add_argument("--cars", default="1,5,10,20,40,60,77,100,150,200")
ap.add_argument("--threads", default="1,2,4")
ap.add_argument("--out", default="../result_model.json")
a = ap.parse_args()

m = M.build()
sd = torch.load(a.weights, map_location="cpu", weights_only=True)
m.load_state_dict(sd.get("state_dict", sd) if isinstance(sd, dict) else sd)
m.eval()
W, F = 20, 8

res = {"host": platform.node(), "machine": platform.machine(), "torch": torch.__version__,
       "cpu_count": os.cpu_count(), "weights": a.weights, "params": M.param_count(m),
       "temp_start_c": temp_c(), "freq_start_mhz": freq_mhz(), "single": {}, "cars": {}}

for th in [int(t) for t in a.threads.split(",")]:
    torch.set_num_threads(th)
    x = torch.randn(1, W, F)
    with torch.no_grad():
        for _ in range(200):
            m(x)
        ms = []
        for _ in range(a.single_iters):
            t0 = time.perf_counter()
            torch.softmax(m(x), dim=-1)
            ms.append((time.perf_counter() - t0) * 1000)
    res["single"][str(th)] = stats(ms)
    print("single", th, res["single"][str(th)], flush=True)

for th in [int(t) for t in a.threads.split(",")]:
    torch.set_num_threads(th)
    res["cars"][str(th)] = {}
    for n in [int(c) for c in a.cars.split(",")]:
        xs = torch.randn(n, W, F)
        seq, bat = [], []
        with torch.no_grad():
            for _ in range(20):
                m(xs)
            for _ in range(a.steps):
                t0 = time.perf_counter()
                for i in range(n):
                    torch.softmax(m(xs[i:i + 1]), dim=-1)
                seq.append((time.perf_counter() - t0) * 1000)
                t0 = time.perf_counter()
                torch.softmax(m(xs), dim=-1)
                bat.append((time.perf_counter() - t0) * 1000)
        r = {"sequential": stats(seq), "batched": stats(bat)}
        res["cars"][str(th)][str(n)] = r
        print("cars", th, n, "seq p50", r["sequential"]["p50_ms"], "p99", r["sequential"]["p99_ms"],
              "| batch p50", r["batched"]["p50_ms"], "p99", r["batched"]["p99_ms"], flush=True)

res["temp_end_c"] = temp_c()
res["freq_end_mhz"] = freq_mhz()
json.dump(res, open(a.out, "w"), ensure_ascii=False, indent=1)
print("temp", res["temp_start_c"], "->", res["temp_end_c"], "freq", res["freq_start_mhz"], "->", res["freq_end_mhz"])
print("wrote", a.out)
