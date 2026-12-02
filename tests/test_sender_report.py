"""sender 的端到端延遲回報測試（待處理 #5）。

不連網路：用 httpx.MockTransport 假裝 MEC App（/bsm）與面板匯聚服務（/api/ue_report），
換掉 sumo_ue_sender.build_client，再用重播模式跑 main()。
確認：每秒回報一次、回報失敗不影響送 BSM、--no-report 與 --target 不回報。
"""
from __future__ import annotations

import gzip
import json
import pathlib
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx                                       # noqa: E402
import ue.sumo_ue_sender as S                      # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  — {detail}" if detail and not cond else ""))


class FakeNet:
    """假的 MEC App＋匯聚服務。report_mode: ok | timeout | 500"""

    def __init__(self, report_mode="ok"):
        self.report_mode = report_mode
        self.bsm = 0
        self.reports: list[dict] = []
        self.report_calls = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/bsm"):
            self.bsm += 1
            now = time.time()
            return httpx.Response(200, json={
                "ts_recv": now, "ts_window_ready": now, "ts_infer_done": now, "ts_resp": now,
                "risk_pred": 0, "risk_rule": 0, "ttc_now": None})
        if request.url.path.endswith("/api/ue_report"):
            self.report_calls += 1
            self.report_url = str(request.url)
            if self.report_mode == "timeout":
                raise httpx.ReadTimeout("假的逾時", request=request)
            if self.report_mode == "500":
                return httpx.Response(500)
            self.reports.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    def client(self, interface, timeout):
        return httpx.Client(timeout=timeout, transport=httpx.MockTransport(self.handler))


tmp = pathlib.Path(tempfile.mkdtemp())
states = tmp / "states.jsonl.gz"
STEPS, CARS = 25, 3                    # --realtime：每步睡 0.1 秒 → 約 2.4 秒
with gzip.open(states, "wt", encoding="utf-8") as fh:
    for i in range(STEPS):
        for c in range(CARS):
            fh.write(json.dumps({"sim_time": round(i * 0.1, 1), "vehicle_id": f"v{c}",
                                 "intersection": "A"}) + "\n")


def run(net: FakeNet, *extra):
    orig = S.build_client
    S.build_client = net.client
    try:
        rc = S.main(["--intersection", "A", "--replay", str(states), "--realtime",
                     "--out", str(tmp / "ue.jsonl"), *extra])
    finally:
        S.build_client = orig
    return rc


print("\n[sender] 正常回報")
net = FakeNet("ok")
t0 = time.monotonic()
rc = run(net)
el = time.monotonic() - t0
n_vals = sum(len(r["values"]) for r in net.reports)
check("BSM 全部送出、結束碼 0", net.bsm == STEPS * CARS and rc == 0, f"{net.bsm} rc={rc}")
check(f"約每秒回報一次（{el:.1f} 秒 → {len(net.reports)} 次，含最後一批）",
      int(el) <= len(net.reports) <= int(el) + 2, str(len(net.reports)))
check("所有成功的 T_total 都回報了（含結束時最後一批）", n_vals == STEPS * CARS, str(n_vals))
r0 = net.reports[0]
check("回報格式：node/values/errors/sim_time/ts",
      r0["node"] == "a" and isinstance(r0["values"], list) and r0["errors"] == 0
      and isinstance(r0["sim_time"], float) and isinstance(r0["ts"], float), str(r0))
check("預設回報網址 = mep_gateway 的 /mec/dash/api/ue_report",
      net.report_url == "http://172.16.6.100/mec/dash/api/ue_report", net.report_url)
check("最後一批的 sim_time 是最後一步", net.reports[-1]["sim_time"] == round((STEPS - 1) * 0.1, 1),
      str(net.reports[-1]["sim_time"]))

print("\n[sender] 回報失敗不影響 BSM")
for mode in ("timeout", "500"):
    net = FakeNet(mode)
    rc = run(net)
    check(f"回報 {mode}：BSM 仍全部送出、結束碼 0、有嘗試回報",
          net.bsm == STEPS * CARS and rc == 0 and net.report_calls >= 2,
          f"bsm={net.bsm} rc={rc} calls={net.report_calls}")

print("\n[sender] 關掉回報")
net = FakeNet("ok")
run(net, "--no-report")
check("--no-report 不回報", net.report_calls == 0 and net.bsm == STEPS * CARS, str(net.report_calls))
net = FakeNet("ok")
run(net, "--target", "http://cloud.example/v2x")
check("--target（Cloud 對照組）預設不回報", net.report_calls == 0 and net.bsm == STEPS * CARS)
net = FakeNet("ok")
run(net, "--target", "http://cloud.example/v2x", "--report-url", "http://dash.example/api/ue_report",
    "--limit", "10")
check("--target 加 --report-url 才回報；--limit 結束時也送出最後一批",
      net.report_calls >= 1 and sum(len(r["values"]) for r in net.reports) == 10, str(net.reports))

print("\n[sender] E2EReporter 單元")
clock = [0.0]
net = FakeNet("ok")
cl = net.client(None, 1.0)
rep = S.E2EReporter(cl, "http://x/api/ue_report", "b", clock=lambda: clock[0])
for i in range(2500):
    rep.add({"t_total_ms": 1.23456 + i * 0}, 3.0)
rep.add({"error": "x"}, 3.1)
rep.maybe_flush()
check("不到 1 秒不送", net.report_calls == 0)
clock[0] = 1.0
rep.maybe_flush()
b = net.reports[-1]
check("超過 2000 筆只送最後 2000、四捨五入到 0.001、帶失敗數",
      len(b["values"]) == 2000 and b["values"][0] == 1.235 and b["errors"] == 1 and b["sim_time"] == 3.1, str(b)[:200])
clock[0] = 5.0
rep.maybe_flush()
check("沒有新資料就不送空回報", net.report_calls == 1)

print(f"\n{'='*58}\n通過 {len(PASS)} 項，失敗 {len(FAIL)} 項")
if FAIL:
    for f in FAIL:
        print(f"  FAILED: {f}")
    sys.exit(1)
print("全部通過")
