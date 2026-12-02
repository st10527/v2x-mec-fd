"""匯聚服務：輪詢各路口 MEC App 的 /recent，彙整後提供面板。

架構（同一個行程做兩件事：彙整資料＋提供網頁）：

    MEC App A  GET /recent?since=…  ┐
    MEC App B  GET /recent?since=…  ┴─ 經 Kong，每 0.5 秒輪詢 ─→ 本服務（172.16.6.10:5010）
                                                                    ├ GET /           面板（Ariel 的 index.html）
                                                                    ├ GET /api/live   彙整後的即時資料
                                                                    ├ POST /api/ue_report  UE 端到端延遲回報
                                                                    ├ POST/GET /api/focus  單車視角選的車（#24，筆電 bridge.py 讀）
                                                                    ├ GET /showcase.json   「成果展示」模式的靜態檔
                                                                    ├ GET /replay_live_YYYYMMDD.json  歷史回放檔
                                                                    ├ GET /replay_fdcompare_a.json    協同對照回放檔
                                                                    ├ GET  /api/sender/status      ┐ 代轉 VM2 sender-ctl
                                                                    ├ POST /api/sender/start/{id}  │（192.168.113.132:5020，
                                                                    ├ POST /api/sender/stop        ┘  #23 網頁控制 sender）
                                                                    └ GET /healthz
    瀏覽器 → Kong /mec/dash/… →（strip_path）→ 本服務收到 /…

    端到端延遲（待處理 #5，11/28）：T_total（UE 送出 → 5G → Kong → MEC → 回到 UE）只有 UE 量得到，
    MEC 不知道。所以 VM2 的 sender 每 1 秒把這段期間量到的 T_total 原始值 POST 過來：

    VM2 sender ──（同一個綁 uesimtun0 的 client，經 5G → Kong /mec/dash）──→ POST /api/ue_report
        {"node": "a", "values": [1.71, …], "errors": 0, "sim_time": 123.4, "ts": …}
    本服務每個路口留最近 1000 筆 → /api/live 的 median_e2e_ms、p95_e2e_ms、e2e_age_s…
    只存在記憶體，本服務重啟就清空（預期行為）。不碰 MEC 推論路徑。

設計重點：
- 輪詢（pull）而非推送：不碰 MEC 的推論路徑，開幾個瀏覽器 MEC 都只被問一次
- 用 since=<seq> 去重複；MEC 回的 gap > 0 表示中間有資料被擠出緩衝 → 累計在 gap_total，面板可標示「漏 N 筆」
- MEC 的 started 變了 = App 重啟、seq 從 1 重來 → since 移到新的 latest_seq
- 累計告警從 0 開始（11/29）：每個路口第一次連上 MEC（含 MEC 重啟）時，只把 since 移到 latest_seq，
  暫存區（最多 5000 筆）裡的舊紀錄不算進累計告警、警示表、車輛；面板按「▶ 現場 SUMO」
  （POST /api/sender/start/… 成功）時，累計告警、兩份警示表、車輛也歸零
- 只存在記憶體：每台車最新狀態、最近警示、最近延遲。不用資料庫
- 「每台車只留最新」是刻意的（面板只畫現在），完整紀錄在 MEC 的 inference_*.jsonl

啟動（VM1，systemd 見 tools/install_mec_dash.sh）：
    .venv/bin/python -m uvicorn dashboard.server:app --host 172.16.6.10 --port 5010

環境變數：
    DASH_UPSTREAM   上游網址樣板，預設 http://172.16.6.100/mec/v2x/{node}（經 Kong）
    DASH_NODES      路口清單，預設 a,b
    DASH_POLL_S     輪詢間隔秒數，預設 0.5；設 0 = 不輪詢（測試用）
    SENDER_CTL_URL    VM2 sender 控制服務，預設 http://192.168.113.132:5020（#23）
    SENDER_CTL_TOKEN  sender 控制服務的權杖（systemd drop-in 從 /etc/v2x/sender_ctl.env 讀；不進 git）
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import statistics
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

log = logging.getLogger("mec_dash")
logging.basicConfig(level=os.environ.get("DASH_LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s [%(name)s] %(message)s")

HERE = Path(__file__).resolve().parent
UPSTREAM = os.environ.get("DASH_UPSTREAM", "http://172.16.6.100/mec/v2x/{node}")
NODES = [n.strip().upper() for n in os.environ.get("DASH_NODES", "a,b").split(",") if n.strip()]
POLL_S = float(os.environ.get("DASH_POLL_S", "0.5"))

VEHICLE_TTL_S = 5.0      # 幾秒沒收到這台車的新紀錄就從畫面移除（車已離開路口）
ALERTS_MAX = 200         # 最近警示保留幾筆
LAT_WINDOW = 1000        # 延遲中位數用最近幾筆算
RATE_WINDOW_S = 5.0      # 每秒筆數用最近幾秒算
E2E_WINDOW = 1000        # 端到端延遲用最近幾筆算
E2E_REPORT_MAX = 2000    # 一次回報最多幾筆
E2E_VALUE_MAX = 10000.0  # 單筆上限（ms，不含）；sender 逾時 5 秒，正常不會超過


class NodeState:
    """單一路口的輪詢狀態。"""

    def __init__(self, node: str) -> None:
        self.node = node
        self.since = 0                     # 下次要 seq > since 的紀錄
        self.started: float | None = None  # MEC App 啟動時間；變了＝重啟過
        self.latest_seq = 0
        self.gap_total = 0                 # 累計漏掉的筆數
        self.records_total = 0             # 累計收到的筆數
        self.restarts = 0                  # 偵測到 MEC App 重啟的次數
        self.last_ok: float | None = None  # 上次輪詢成功的時間
        self.error: str | None = None      # 上次輪詢失敗的原因（成功後清掉）
        self.latest: dict[str, Any] | None = None   # 這個路口最新一筆
        self.t2t3 = deque(maxlen=LAT_WINDOW)        # MEC 處理時間 T2+T3（ms）
        self.t3 = deque(maxlen=LAT_WINDOW)          # 模型推論時間 T3（ms）
        self.counts = deque()                       # (收到時間, 累計筆數)，算每秒筆數
        self.e2e = deque(maxlen=E2E_WINDOW)         # UE 回報的端到端 T_total（ms）
        self.e2e_last: float | None = None          # 上次收到 UE 回報的時間
        self.e2e_errors_total = 0                   # UE 回報的累計送出失敗數

    def rate_hz(self, now: float) -> float:
        while self.counts and now - self.counts[0][0] > RATE_WINDOW_S:
            self.counts.popleft()
        if len(self.counts) < 2:
            return 0.0
        (t0, n0), (t1, n1) = self.counts[0], self.counts[-1]
        return round((n1 - n0) / (t1 - t0), 1) if t1 > t0 else 0.0


def _level(rec: dict[str, Any]) -> int:
    """「AI＋TTC 規則」的警示等級：模型與規則取較高者（-1＝模型還沒輸出，當 0）。"""
    return max(int(rec.get("risk_pred") or 0), int(rec.get("risk_rule") or 0), 0)


def _level_model(rec: dict[str, Any]) -> int:
    """「AI 模型」（純模型）的警示等級：只看 risk_pred（-1＝模型還沒輸出，當 0）。

    11/28（待處理 #4a）：規格書 的 TTC 規則是對照組，面板預設只看模型；max 版留作切換。
    """
    return max(int(rec.get("risk_pred") or 0), 0)


# 兩份警示清單：鍵 → 算等級的函式。規則相同（等級升高或第一次就 ≥ 1 才記一筆），只差等級怎麼算
LEVEL_FUNCS = {"model": _level_model, "max": _level}


class Aggregator:
    """彙整各路口 /recent 的結果。ingest() 不做任何網路 I/O，方便測試。"""

    def __init__(self, nodes: list[str]) -> None:
        self.nodes = {n: NodeState(n) for n in nodes}
        self.vehicles: dict[tuple[str, str], dict[str, Any]] = {}   # (路口, 車號) → 最新紀錄
        # 兩份警示清單（#4a）：model＝純模型、max＝模型與規則取高者。alerts 是 alerts_max 的別名（舊欄位）
        self.alerts_model: deque[dict[str, Any]] = deque(maxlen=ALERTS_MAX)
        self.alerts_max: deque[dict[str, Any]] = deque(maxlen=ALERTS_MAX)
        self.alerts = self.alerts_max
        # 累計告警次數（不受 ALERTS_MAX 限制）：清單 → 路口 → {1: 注意筆數, 2: 危險筆數}
        self.alert_counts = {k: {n: {1: 0, 2: 0} for n in nodes} for k in LEVEL_FUNCS}

    # -- 寫入 ---------------------------------------------------------------
    def ingest(self, node: str, resp: dict[str, Any], now: float | None = None) -> None:
        """吃進一次 /recent 的回應，更新狀態。"""
        now = time.time() if now is None else now
        st = self.nodes[node]
        started = resp.get("started")
        first = st.started is None
        latest_seq = int(resp.get("latest_seq") or 0)
        if first or started != st.started:
            # 第一次連上，或 MEC App 重啟（started 改變、seq 從 1 重來）：
            # 只把讀取位置移到最新，暫存區裡的舊紀錄不算進累計告警、警示表、車輛（11/29，累計從 0 開始）。
            # 車輛等下一輪有新紀錄就會出現；第一次連上時 MEC 早就丟掉的舊資料也不算「漏」
            if first:
                log.info("路口 %s 第一次連上 MEC：跳過暫存區舊紀錄，從 seq %d 之後開始", node, latest_seq)
            else:
                log.warning("路口 %s 的 MEC App 重啟過（started 改變），跳過舊紀錄，從 seq %d 之後開始",
                            node, latest_seq)
                st.restarts += 1
            st.started, st.since, st.latest_seq = started, latest_seq, latest_seq
            st.counts.append((now, st.records_total))
            st.last_ok, st.error = now, None
            return
        gap = int(resp.get("gap") or 0)
        if gap:
            st.gap_total += gap
            log.warning("路口 %s 漏了 %d 筆（輪詢太慢或暫停太久）", node, gap)
        st.latest_seq = latest_seq

        for rec in resp.get("records") or []:
            st.since = max(st.since, int(rec["seq"]))
            st.records_total += 1
            st.latest = rec
            t2, t3 = rec.get("t2_feature_ms"), rec.get("t3_infer_ms")
            if t2 is not None and t3 is not None:
                st.t2t3.append(t2 + t3)
                st.t3.append(t3)
            key = (node, str(rec.get("vehicle_id")))
            prev = self.vehicles.get(key)
            levels = {k: f(rec) for k, f in LEVEL_FUNCS.items()}
            # 警示：等級升高（或第一次就 ≥1）才記一筆，避免同一台車每 0.1 秒刷一次；兩份清單各自判斷
            for k, lvl in levels.items():
                if lvl >= 1 and (prev is None or lvl > prev["level_" + k]):
                    getattr(self, "alerts_" + k).appendleft(self._alert(node, rec, lvl, now))
                    self.alert_counts[k][node][lvl] += 1
            # level＝max（舊欄位，保留相容）；level_model／level_max 給面板依「判斷依據」切換
            self.vehicles[key] = {**rec, "node": node, "level": levels["max"],
                                  "level_model": levels["model"], "level_max": levels["max"], "seen": now}
        st.counts.append((now, st.records_total))
        st.last_ok, st.error = now, None

    def reset_alerts(self) -> None:
        """累計告警、兩份警示表、車輛歸零（面板按「▶ 現場 SUMO」成功後，每次展示從 0 開始；11/29）。

        車輛也清掉：新一輪 sender 的車號會跟上一輪重複（SUMO 從頭跑），留著舊的等級會讓新車
        「等級沒有升高」而不記警示。輪詢位置（since）、延遲統計不動。"""
        for k in LEVEL_FUNCS:
            getattr(self, "alerts_" + k).clear()
            for c in self.alert_counts[k].values():
                c[1] = c[2] = 0
        self.vehicles.clear()

    def fail(self, node: str, err: str) -> None:
        self.nodes[node].error = err

    def ue_report(self, node: str, values: list[float], errors: int = 0,
                  now: float | None = None) -> None:
        """吃進一次 UE 的端到端延遲回報（已驗證過的值）。"""
        st = self.nodes[node]
        st.e2e.extend(values)
        st.e2e_errors_total += errors
        if values:
            # 只有失敗、沒有成功的值：不更新時間，面板過 5 秒就顯示「未回報」，不讓舊數字看起來是新的
            st.e2e_last = time.time() if now is None else now

    @staticmethod
    def _alert(node: str, rec: dict[str, Any], lvl: int, now: float) -> dict[str, Any]:
        return {
            "node": node, "seq": rec.get("seq"), "vehicle_id": rec.get("vehicle_id"),
            "level": lvl, "risk_pred": rec.get("risk_pred"), "risk_rule": rec.get("risk_rule"),
            "conflict_with": rec.get("conflict_with"), "rule_target": rec.get("rule_target"),
            "ttc_now": rec.get("ttc_now"), "rel_dist": rec.get("rel_dist"),
            "sim_time": rec.get("sim_time"), "x": rec.get("x"), "y": rec.get("y"),
            "t3_infer_ms": rec.get("t3_infer_ms"), "ts": now,
        }

    # -- 讀取 ---------------------------------------------------------------
    def prune(self, now: float) -> None:
        for k in [k for k, v in self.vehicles.items() if now - v["seen"] > VEHICLE_TTL_S]:
            del self.vehicles[k]

    def live(self, now: float | None = None) -> dict[str, Any]:
        """GET /api/live 的內容。"""
        now = time.time() if now is None else now
        self.prune(now)
        nodes = {}
        for n, st in self.nodes.items():
            lat = st.latest or {}
            nodes[n] = {
                "ok": st.error is None and st.last_ok is not None,
                "error": st.error,
                "last_ok_age_s": None if st.last_ok is None else round(now - st.last_ok, 2),
                "latest_seq": st.latest_seq,
                "records_total": st.records_total,
                "gap_total": st.gap_total,
                "restarts": st.restarts,
                "rate_hz": st.rate_hz(now),
                "vehicles": sum(1 for (vn, _) in self.vehicles if vn == n),
                "median_mec_ms": _median(st.t2t3),     # MEC 處理時間 T2+T3
                "median_t3_ms": _median(st.t3),        # 模型推論 T3
                "model_round": lat.get("model_round"),
                "model_path": lat.get("model_path"),
                # 端到端（UE 回報，最近 1000 筆）；e2e_age_s > 5 前端就當「未回報」
                "median_e2e_ms": _median(st.e2e),
                "p95_e2e_ms": _p95(st.e2e),
                "e2e_count": len(st.e2e),
                "e2e_age_s": None if st.e2e_last is None else round(now - st.e2e_last, 2),
                "e2e_errors_total": st.e2e_errors_total,
                # 累計告警次數（#4a 的「AI 風險告警」卡片）：這次啟動 sender 以來
                # （按「▶ 現場 SUMO」歸零；匯聚服務啟動時也是 0，不算 MEC 暫存區的舊紀錄）
                "alert_counts": {k: {"caution": c[n][1], "danger": c[n][2]}
                                 for k, c in self.alert_counts.items()},
            }
        vehicles = sorted(self.vehicles.values(), key=lambda v: (v["node"], -v["level"], str(v["vehicle_id"])))
        return {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "poll_interval_s": POLL_S,
            "nodes": nodes,
            "vehicles": [{k: v for k, v in x.items() if k != "seen"} for x in vehicles],
            # 兩份警示（#4a）：alerts_model＝純模型（面板預設）、alerts_max＝模型與規則取高者；
            # alerts 是舊欄位＝alerts_max，保留以免其他地方壞掉
            "alerts_model": list(self.alerts_model)[:50],
            "alerts_max": list(self.alerts_max)[:50],
            "alerts": list(self.alerts_max)[:50],
            "note": ("median_mec_ms 為 MEC 處理時間 T2+T3；median_e2e_ms 為 UE 回報的端到端 "
                     "T_total（UE→5G→MEC→5G→UE，VM2 自己計時），最近 1000 筆"),
        }


def _median(d: deque) -> float | None:
    return round(statistics.median(d), 3) if d else None


def _p95(d: deque) -> float | None:
    """跟 sender 結束時印的 p95 同一種算法（排序後取第 int(n×0.95) 個）。"""
    if not d:
        return None
    arr = sorted(d)
    return round(arr[min(len(arr) - 1, int(len(arr) * 0.95))], 3)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def validate_ue_report(body: Any) -> tuple[str, list[float], int]:
    """驗證 POST /api/ue_report 的內容；不合法丟 ValueError（端點轉成 422）。"""
    if not isinstance(body, dict):
        raise ValueError("內容要是 JSON 物件")
    node = body.get("node")
    if not isinstance(node, str) or node.strip().upper() not in AGG.nodes:
        raise ValueError(f"node 要是 {sorted(AGG.nodes)} 其中之一")
    values = body.get("values")
    if not isinstance(values, list):
        raise ValueError("values 要是數字陣列")
    if len(values) > E2E_REPORT_MAX:
        raise ValueError(f"values 最多 {E2E_REPORT_MAX} 筆")
    for v in values:
        # v == v 排除 NaN
        if not _is_num(v) or v != v or not (0 <= v < E2E_VALUE_MAX):
            raise ValueError(f"values 每個值要是 0 ≤ v < {E2E_VALUE_MAX:g} 的數字")
    errors = body.get("errors", 0)
    if errors is None:
        errors = 0
    if not isinstance(errors, int) or isinstance(errors, bool) or errors < 0:
        raise ValueError("errors 要是 ≥ 0 的整數")
    return node.strip().upper(), [float(v) for v in values], errors


AGG = Aggregator(NODES)


async def _poll_loop() -> None:
    """背景輪詢：每 POLL_S 秒對每個路口問一次 /recent。"""
    async with httpx.AsyncClient(timeout=2.0) as client:
        while True:
            t0 = time.monotonic()
            for n, st in AGG.nodes.items():
                url = UPSTREAM.format(node=n.lower()) + "/recent"
                try:
                    r = await client.get(url, params={"since": st.since, "limit": 5000})
                    r.raise_for_status()
                    AGG.ingest(n, r.json())
                except Exception as e:          # 網路斷、MEC 沒開都只記錄，不讓迴圈停
                    msg = f"{type(e).__name__}: {e}"[:200]
                    if st.error != msg:
                        log.warning("輪詢路口 %s 失敗：%s", n, msg)
                    AGG.fail(n, msg)
            await asyncio.sleep(max(0.0, POLL_S - (time.monotonic() - t0)))


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_poll_loop()) if POLL_S > 0 else None
    log.info("匯聚服務啟動：路口 %s，上游 %s，每 %.1f 秒輪詢", NODES, UPSTREAM, POLL_S)
    yield
    if task:
        task.cancel()


app = FastAPI(title="V2X 匯聚服務（面板）", version="1.0", lifespan=lifespan)

# Kong 是 strip_path：瀏覽器打 /mec/dash（沒有結尾斜線）時本服務一樣收到 "/"，
# 但前端用相對路徑 ./showcase.json 會變成 /mec/showcase.json 而失敗。
# 所以送網頁時在 <head> 塞一行：網址不是以 / 或 .html 結尾就補上斜線。不改 Ariel 的原檔。
_SLASH_FIX = ("<script>if(!/\\/$|\\.html$/.test(location.pathname))"
              "location.replace(location.pathname+'/'+location.search+location.hash);</script>")


@app.get("/", response_class=HTMLResponse)
@app.get("/index.html", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    html = (HERE / "index.html").read_text(encoding="utf-8")
    html = html.replace("<head>", "<head>" + _SLASH_FIX, 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/api/live")
async def api_live() -> dict[str, Any]:
    return AGG.live()


@app.post("/api/ue_report")
async def api_ue_report(request: Request) -> dict[str, Any]:
    """VM2 sender 每秒回報這段期間的端到端 T_total（ms）。不合法回 422。"""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(422, "內容不是 JSON")
    try:
        node, values, errors = validate_ue_report(body)
    except ValueError as e:
        raise HTTPException(422, str(e))
    AGG.ue_report(node, values, errors)
    return {"ok": True, "node": node, "accepted": len(values)}


# ---- 單車視角（待處理 #24，11/29）----
#   瀏覽器（面板選一台車）→ POST /api/focus（選取改變時＋每 1 秒心跳）
#   筆電 pico/bridge.py → GET /api/focus（每 0.2 秒）→ USB → Pico 車機燈號
#   只存最後一筆在記憶體，不寫檔；age_s 由伺服器算（收到後過了幾秒），bridge.py 用它判斷分頁是否還開著
FOCUS_BODY_MAX = 1024
FOCUS_VID_MAX = 64
FOCUS_MODES = ("live", "replay", "fdcompare")
FOCUS_BASES = ("model", "max")
_focus: dict[str, Any] | None = None       # 最後一筆（已驗證）
_focus_at: float | None = None             # 伺服器收到的時間


def validate_focus(body: Any) -> dict[str, Any]:
    """驗證 POST /api/focus 的內容；不合法丟 ValueError（端點轉成 400）。回傳整理過的內容。"""
    if not isinstance(body, dict):
        raise ValueError("內容要是 JSON 物件")
    node = body.get("node")
    if node is not None and node not in ("A", "B"):
        raise ValueError("node 要是 A、B 或 null")
    vid = body.get("vid")
    if vid is not None and (not isinstance(vid, str) or not vid or len(vid) > FOCUS_VID_MAX):
        raise ValueError(f"vid 要是 1～{FOCUS_VID_MAX} 字的字串或 null")
    level = body.get("level")
    if not isinstance(level, int) or isinstance(level, bool) or not -1 <= level <= 2:
        raise ValueError("level 要是 -1、0、1、2")
    mode = body.get("mode")
    if mode is not None and mode not in FOCUS_MODES:
        raise ValueError(f"mode 要是 {FOCUS_MODES} 其中之一")
    basis = body.get("basis")
    if basis is not None and basis not in FOCUS_BASES:
        raise ValueError(f"basis 要是 {FOCUS_BASES} 其中之一")
    auto = body.get("auto", False)
    if not isinstance(auto, bool):
        raise ValueError("auto 要是 true／false")
    if vid is None:
        level = -1          # 沒選車＝熄燈，不管送來的 level
    return {"node": node, "vid": vid, "level": level, "mode": mode, "basis": basis, "auto": auto}


@app.post("/api/focus")
async def api_focus_post(request: Request) -> dict[str, Any]:
    """面板回報「單車視角」選的車。不合法回 400。"""
    global _focus, _focus_at
    raw = await request.body()
    if len(raw) > FOCUS_BODY_MAX:
        raise HTTPException(400, f"內容超過 {FOCUS_BODY_MAX} bytes")
    try:
        body = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "內容不是 JSON")
    try:
        _focus = validate_focus(body)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _focus_at = time.time()
    return {"ok": True}


@app.get("/api/focus")
async def api_focus_get() -> JSONResponse:
    """最後一筆選車＋age_s；從沒收過回 {"level": -1, "vid": null, "age_s": null}。"""
    if _focus is None:
        body: dict[str, Any] = {"level": -1, "vid": None, "age_s": None}
    else:
        body = {**_focus, "age_s": round(time.time() - _focus_at, 2)}
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


# 歷史回放檔：完整比對，防止路徑穿越
#   replay_live_YYYYMMDD：dashboard/make_replay.py 產生（不進 git）
#   replay_fdcompare_a：協同對照（dashboard/make_fd_compare.py 產生，進 git；11/28）
_PLAYBACK_NAME = re.compile(r"replay_live_\d{8}|replay_fdcompare_a")


@app.get("/{name}.json")
async def static_json(name: str) -> FileResponse:
    """showcase.json：「成果展示」模式的靜態檔（git 裡，dashboard/make_showcase.py 產生）。
    replay_live_YYYYMMDD.json：歷史回放模式的錄製資料，檔案不存在回 404。
    replay_fdcompare_a.json：歷史回放「協同對照」（A 路口 5 件），檔案不存在回 404。
    /live.json、/replay.json（Ariel 的舊模式）11/27 拿掉（待處理 #21、#6）；
    /data.json（「歷史資料」模式）11/29 拿掉（待處理 #14），回 404。"""
    if name == "showcase":
        return FileResponse(HERE / "showcase.json", headers={"Cache-Control": "no-store"})
    if _PLAYBACK_NAME.fullmatch(name):
        path = HERE / f"{name}.json"
        if not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, headers={"Cache-Control": "no-cache"})
    raise HTTPException(404)


# ---- 網頁控制 sender（待處理 #23，11/28）：代轉給 VM2 的 sender-ctl（ue/sender_ctl.py）----
#   面板 → Kong /mec/dash → 本服務 /api/sender/... → http://192.168.113.132:5020/...（帶 X-Token）
#   只有固定預設（白名單），不能從網頁給任意指令或參數。VM2 連不到 → 502，不影響 /api/live
SENDER_CTL_URL = os.environ.get("SENDER_CTL_URL", "http://192.168.113.132:5020").rstrip("/")
# 11/28 使用者：拿掉「重播車流」（會讓人以為不是現場 SUMO；要看大量車流用歷史回放）
_SENDER_PRESET = re.compile(r"live03|live10")
SENDER_TIMEOUT = {"status": 2.0, "stop": 15.0, "start": 20.0}   # start＝先停舊的（最多約 13 秒）＋啟動檢查 2 秒
_sender_transport: httpx.AsyncBaseTransport | None = None      # 測試時換成 httpx.MockTransport


async def _sender_call(method: str, path: str, kind: str) -> JSONResponse:
    token = os.environ.get("SENDER_CTL_TOKEN", "")
    if not token:
        return JSONResponse({"detail": "sender 控制服務未設定（mec-dash 沒有 SENDER_CTL_TOKEN）"}, status_code=503)
    try:
        async with httpx.AsyncClient(timeout=SENDER_TIMEOUT[kind], transport=_sender_transport) as client:
            r = await client.request(method, SENDER_CTL_URL + path, headers={"X-Token": token})
    except httpx.TimeoutException as e:
        return JSONResponse({"detail": f"sender 控制服務沒有回應（逾時 {SENDER_TIMEOUT[kind]:g} 秒）：{type(e).__name__}"},
                            status_code=502)
    except httpx.HTTPError as e:
        return JSONResponse({"detail": f"sender 控制服務連不上：{type(e).__name__}: {e}"[:300]}, status_code=502)
    if r.status_code == 401:
        return JSONResponse({"detail": "sender 控制服務拒絕：權杖不符（檢查兩台的 /etc/v2x/sender_ctl.env）"},
                            status_code=502)
    try:
        body = r.json()
    except ValueError:
        return JSONResponse({"detail": f"sender 控制服務回應不是 JSON（HTTP {r.status_code}）"}, status_code=502)
    return JSONResponse(body, status_code=r.status_code, headers={"Cache-Control": "no-store"})


@app.get("/api/sender/status")
async def api_sender_status() -> JSONResponse:
    return await _sender_call("GET", "/status", "status")


@app.post("/api/sender/start/{preset_id}")
async def api_sender_start(preset_id: str) -> JSONResponse:
    if not _SENDER_PRESET.fullmatch(preset_id):
        raise HTTPException(404, "沒有這個預設")
    resp = await _sender_call("POST", f"/start/{preset_id}", "start")
    if resp.status_code == 200:
        # 每次展示從 0 開始：累計告警、兩份警示表、車輛歸零（11/29）。失敗（502／503／409…）不動
        AGG.reset_alerts()
        log.info("sender %s 啟動成功：累計告警、警示表歸零", preset_id)
    return resp


@app.post("/api/sender/stop")
async def api_sender_stop() -> JSONResponse:
    return await _sender_call("POST", "/stop", "stop")


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {"status": "ok", "nodes": {n: st.error is None and st.last_ok is not None
                                      for n, st in AGG.nodes.items()}}
