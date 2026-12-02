"""UE 端 V2X 訊息傳送程式（SPEC §3.2、§5.1）。

改寫自平台範例 KevinTseng-0430/SUMO-V2X-TTC 的 UE sender，主要差異：
  * 支援 --intersection A|B，兩個路口各跑一份，打到不同的 Kong 路由
  * 訊息欄位改為 SPEC §5.1 的格式（參考 SAE J2735 BSM）
  * 量測 T1 與 T4（SPEC §8.2），把往返各段時間寫進 UE 端 log
  * 除了 TraCI 即時模式，另提供 replay 模式：直接重播
    build_dataset collect 錄下的 states.jsonl.gz，不需要跑 SUMO

封包路徑（SPEC §3.2）：
    UE(uesimtun0) -> UERANSIM -> free5GC(N3->UPF->N6) -> iptables DNAT
    -> Kong -> MEC App

--interface uesimtun0 會把 socket 綁到該介面的位址，確保流量真的走過
5G 核網而不是從主機直接抄捷徑到 MEC App。這件事會被評審問，
走錯路徑的話 SPEC §8.1 的 MEC vs Cloud 延遲對照就沒有意義。

用法：
    # 即時模式（VM2，需要 SUMO）
    python ue/sumo_ue_sender.py --intersection A --interface uesimtun0

    # 展示用即時模式（待處理 #13）：關掉 SSM 的設定檔、只放 30% 車、每步至少 0.1 秒
    python ue/sumo_ue_sender.py --intersection A --interface uesimtun0 \
        --sumocfg demo.sumocfg --scale 0.3 --pace

    # 重播模式（任何機器）
    python ue/sumo_ue_sender.py --intersection A --replay sumo/intersection_a/states.jsonl.gz

    # Cloud 對照組（SPEC §8.1 的 MEC vs Cloud 延遲）
    python ue/sumo_ue_sender.py --intersection A --target http://<cloud>/v2x

端到端延遲回報（待處理 #5，11/28）：
    預設每 1 秒把這段期間成功的 T_total（ms）POST 給面板匯聚服務
    （http://172.16.6.100/mec/dash/api/ue_report，用同一個綁 uesimtun0 的 client，經 5G），
    面板即時模式因此能顯示端到端延遲。回報失敗（逾時 0.5 秒）只計數，不影響送 BSM。
    --no-report 關掉；--target（Cloud 對照組）時預設不回報，要回報就明確給 --report-url。
"""
from __future__ import annotations

import argparse
import gzip
import json
import pathlib
import re
import subprocess
import sys
import time
import uuid

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import httpx

from mec_app import config
from training.build_dataset import bsm_record


def interface_address(name: str) -> str:
    """取得指定網卡的 IPv4 位址。

    UE 的 tun 介面（uesimtun0）位址由 free5GC 動態配發（10.60.0.x），
    不能寫死，每次重啟 UERANSIM 都可能不同。
    """
    for cmd in (["ip", "-4", "addr", "show", "dev", name], ["ifconfig", name]):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True,
                                 timeout=5).stdout
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", out)
        if m:
            return m.group(1)
    raise SystemExit(
        f"找不到介面 {name} 的 IPv4 位址。請確認 UERANSIM 已啟動且 "
        f"`ip addr show {name}` 看得到 10.60.0.x（SPEC §3.1）。")


def build_client(interface: str | None, timeout: float) -> httpx.Client:
    """建立 HTTP client，必要時綁定到 UE 的 tun 介面。"""
    if not interface:
        return httpx.Client(timeout=timeout)
    addr = interface_address(interface)
    print(f"綁定 {interface} ({addr}) —— 流量將經 UERANSIM / free5GC")
    return httpx.Client(timeout=timeout,
                        transport=httpx.HTTPTransport(local_address=addr))


def target_url(intersection: str, override: str | None, cfg: dict) -> str:
    """預設打到 MEP Gateway 上本路口的 Kong 路由（SPEC §3.3）。"""
    if override:
        return override.rstrip("/")
    node = intersection.lower()
    gw = cfg["network"]["mep_gateway"]
    route = cfg["nodes"][node]["kong"]["infer_route"]
    return f"http://{gw}{route}"


def send_one(client: httpx.Client, url: str, rec: dict) -> dict:
    """送出一筆 BSM 並量測往返時間（SPEC §8.2 的 T1 與 T4）。"""
    rec = dict(rec, msg_id=str(uuid.uuid4()), ts_ue=time.time())
    t0 = rec["ts_ue"]
    try:
        r = client.post(f"{url}/bsm", json=rec)
        t_back = time.time()
        r.raise_for_status()
        body = r.json()
    except Exception as e:
        return {"msg_id": rec["msg_id"], "error": f"{type(e).__name__}: {e}",
                "ts_ue": t0}
    return {
        "msg_id": rec["msg_id"], "vehicle_id": rec["vehicle_id"],
        "ts_ue": t0, "ts_ue_recv": t_back,
        # MEC App 在回應中帶回自己的時間戳，UE 端據此拆解各段
        "t1_uplink_ms": round((body["ts_recv"] - t0) * 1000, 3),
        "t2_features_ms": round((body["ts_window_ready"] - body["ts_recv"]) * 1000, 3),
        "t3_inference_ms": round((body["ts_infer_done"] - body["ts_window_ready"]) * 1000, 3),
        "t4_downlink_ms": round((t_back - body["ts_resp"]) * 1000, 3),
        "t_total_ms": round((t_back - t0) * 1000, 3),
        "risk_pred": body.get("risk_pred"), "risk_rule": body.get("risk_rule"),
        "ttc_now": body.get("ttc_now"),
    }


REPORT_INTERVAL_S = 1.0     # 每累積幾秒（實際時間）回報一次
REPORT_MAX_VALUES = 2000    # 一次最多送幾筆（超過取最後的）
REPORT_TIMEOUT_S = 0.5      # 回報逾時；回報只是給面板看，不能拖慢送 BSM


class E2EReporter:
    """把 T_total 攢起來，每 ≥ 1 秒 POST 一次給匯聚服務（待處理 #5）。

    任何例外都吞掉、只計數：回報失敗絕不能影響送 BSM。
    """

    def __init__(self, client: httpx.Client, url: str, node: str,
                 interval: float = REPORT_INTERVAL_S, clock=time.monotonic) -> None:
        self.client, self.url, self.node = client, url, node
        self.interval, self.clock = interval, clock
        self.values: list[float] = []
        self.errors = 0
        self.sim_time: float | None = None
        self.last = clock()
        self.ok = 0            # 回報成功次數
        self.failed = 0        # 回報失敗次數

    def add(self, res: dict, sim_time: float | None) -> None:
        if "error" in res:
            self.errors += 1
        else:
            self.values.append(res["t_total_ms"])
        if sim_time is not None:
            self.sim_time = sim_time

    def maybe_flush(self) -> None:
        if self.clock() - self.last >= self.interval:
            self.flush()

    def flush(self) -> None:
        self.last = self.clock()
        if not self.values and not self.errors:
            return
        vals = [round(v, 3) for v in self.values[-REPORT_MAX_VALUES:]]
        body = {"node": self.node, "values": vals, "errors": self.errors,
                "sim_time": self.sim_time, "ts": time.time()}
        self.values, self.errors = [], 0
        try:
            r = self.client.post(self.url, json=body, timeout=REPORT_TIMEOUT_S)
            r.raise_for_status()
            self.ok += 1
        except Exception:
            self.failed += 1


def iter_replay(path, step_length: float, realtime: bool):
    """重播 states.jsonl(.gz)，依 sim_time 分組逐步送出。"""
    p = pathlib.Path(path)
    if not p.exists():
        raise SystemExit(f"{p} 不存在。請先執行 "
                         "`python -m training.build_dataset collect --scenario ...`")
    opener = gzip.open if p.suffix == ".gz" else open
    batch, cur = [], None
    with opener(p, "rt", encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            rec = json.loads(raw)
            t = rec["sim_time"]
            if cur is not None and t != cur:
                yield cur, batch
                if realtime:
                    time.sleep(step_length)
                batch = []
            cur = t
            batch.append(rec)
    if batch:
        yield cur, batch


def resolve_sumocfg(override: str | None, scen: dict) -> pathlib.Path:
    """--sumocfg 只給檔名時，到該路口的場景資料夾找（例如 demo.sumocfg）；否則當路徑。"""
    if not override:
        return config.path(scen["dir"], scen["config"])
    p = pathlib.Path(override)
    if not p.is_absolute() and p.parent == pathlib.Path("."):
        cand = config.path(scen["dir"], override)
        if cand.exists():
            return cand
    if not p.exists():
        raise SystemExit(f"找不到 SUMO 設定檔 {override}")
    return p.resolve()


def iter_traci(scenario: str, cfg: dict, inter: str,
               sumocfg_override: str | None = None, scale: float | None = None):
    """即時模式：TraCI 驅動 SUMO，每步產出該步所有車輛的 BSM。

    狀態擷取直接呼叫 training.build_dataset.iter_states——與建資料集用的是
    同一段程式碼，上線送出的 BSM 與訓練資料因此不會分岔。
    """
    try:
        import traci
    except ImportError:
        raise SystemExit("找不到 traci。請照 README「2. 安裝說明與流程」安裝 SUMO，"
                         "或改用 --replay 模式。")
    from training.build_dataset import _sumo_binary, iter_states
    scen = cfg["sumo"]["scenarios"][scenario]
    sumocfg = resolve_sumocfg(sumocfg_override, scen)
    binary = _sumo_binary()
    cmd = [binary, "-c", str(sumocfg), "--step-length", str(cfg["sumo"]["step_length"])]
    if scale is not None:
        cmd += ["--scale", str(scale)]           # 車流倍率：0.3 = 只放原本 30% 的車
    print(f"SUMO 設定檔 -> {sumocfg}" + (f"（scale {scale}）" if scale is not None else ""))
    traci.start(cmd)
    try:
        for t, batch in iter_states(traci, inter):
            if batch:
                yield t, batch
    finally:
        traci.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--intersection", required=True, choices=["A", "B", "a", "b"])
    ap.add_argument("--interface", default=None,
                    help="綁定的網卡，VM2 上應為 uesimtun0")
    ap.add_argument("--target", default=None,
                    help="覆寫目標 URL；Cloud 對照組用（SPEC §8.1）")
    ap.add_argument("--replay", default=None,
                    help="重播 states.jsonl(.gz) 而非跑 SUMO")
    ap.add_argument("--realtime", action="store_true",
                    help="重播時依 step-length 放慢到真實時間")
    ap.add_argument("--limit", type=int, default=None, help="只送前 N 筆")
    ap.add_argument("--sumocfg", default=None,
                    help="即時模式改用別的 SUMO 設定檔；只給檔名時到該路口的 sumo/ 資料夾找"
                         "（展示用 demo.sumocfg：關掉 SSM，不會覆寫 ssm.xml.gz）")
    ap.add_argument("--scale", type=float, default=None,
                    help="即時模式的車流倍率（SUMO --scale），例如 0.3")
    ap.add_argument("--pace", action="store_true",
                    help="每個時間步至少花 step-length（0.1 秒）實際時間；"
                         "車少時不會比真實快，送不完時不等待（不會追趕）")
    ap.add_argument("--report-url", default=None,
                    help="端到端延遲回報網址（每 1 秒 POST 一次給面板匯聚服務），"
                         "預設 http://<mep_gateway>/mec/dash/api/ue_report；"
                         "--target 時預設不回報")
    ap.add_argument("--no-report", action="store_true",
                    help="不回報端到端延遲給面板")
    ap.add_argument("--timeout", type=float, default=5.0)
    ap.add_argument("--out", default=None,
                    help="UE 端延遲 log 路徑，預設 logs/ue_{路口}.jsonl")
    a = ap.parse_args(argv)

    cfg = config.load()
    inter = a.intersection.upper()
    node = inter.lower()
    url = target_url(inter, a.target, cfg)
    out = pathlib.Path(a.out or config.path("logs", f"ue_{node}.jsonl"))
    out.parent.mkdir(parents=True, exist_ok=True)

    if a.replay and (a.sumocfg or a.scale is not None):
        raise SystemExit("--sumocfg、--scale 只能用在即時模式（不加 --replay）")
    step_len = float(cfg["sumo"]["step_length"])
    source = (iter_replay(a.replay, step_len, a.realtime)
              if a.replay else
              iter_traci(cfg["nodes"][node]["scenario"], cfg, inter, a.sumocfg, a.scale))

    print(f"路口 {inter} -> {url}\n延遲 log -> {out}")
    sent, errors, lat = 0, 0, []
    client = build_client(a.interface, a.timeout)
    report_url = None
    if not a.no_report and (a.report_url or not a.target):
        report_url = a.report_url or f"http://{cfg['network']['mep_gateway']}/mec/dash/api/ue_report"
    reporter = E2EReporter(client, report_url, node) if report_url else None
    print(f"端到端延遲回報 -> {report_url or '關閉'}")
    t_start = time.time()
    next_step = time.monotonic()                 # --pace：下一步最早開始的時間
    sim_first, last_report = None, time.monotonic()
    try:
        with open(out, "a", encoding="utf-8") as fh:
            for sim_t, batch in source:
                if a.pace:
                    now = time.monotonic()
                    if next_step > now:
                        time.sleep(next_step - now)
                    next_step = max(next_step, now) + step_len   # 落後就不追趕
                now = time.monotonic()
                if sim_first is None:
                    sim_first = sim_t
                elif now - last_report >= 30:    # 每 30 秒報一次：模擬時間、實際倍速
                    last_report = now
                    el = time.time() - t_start
                    print(f"  sim {sim_t:.1f}s｜本步 {len(batch)} 台｜已送 {sent:,} 筆｜"
                          f"倍速 {(sim_t - sim_first) / el:.2f}x"
                          + (f"｜回報 成功 {reporter.ok}／失敗 {reporter.failed}" if reporter else ""),
                          flush=True)
                for rec in batch:
                    rec.setdefault("intersection", inter)
                    res = send_one(client, url, rec)
                    fh.write(json.dumps(res, ensure_ascii=False) + "\n")
                    sent += 1
                    if "error" in res:
                        errors += 1
                        if errors <= 3:
                            print(f"  送出失敗：{res['error']}")
                    else:
                        lat.append(res["t_total_ms"])
                    if reporter:
                        reporter.add(res, sim_t)
                        reporter.maybe_flush()
                    if a.limit and sent >= a.limit:
                        raise StopIteration
    except (KeyboardInterrupt, StopIteration):
        pass
    finally:
        try:
            if reporter:
                reporter.flush()                  # 最後一批（含 Ctrl+C、--limit 結束）
        finally:
            client.close()

    dur = time.time() - t_start
    print(f"\n送出 {sent:,} 筆（失敗 {errors}）耗時 {dur:.1f}s")
    if lat:
        arr = sorted(lat)
        p50 = arr[len(arr) // 2]
        p95 = arr[min(len(arr) - 1, int(len(arr) * 0.95))]
        print(f"端到端延遲 T_total：中位數 {p50:.2f} ms、p95 {p95:.2f} ms、"
              f"最大 {arr[-1]:.2f} ms")
    return 0 if errors == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
