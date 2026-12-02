"""VM2 sender 控制服務（待處理 #23，11/28）：讓面板用按鈕啟動／停止 A、B 兩個 sender。

只有固定預設，不能從網頁給任意指令或參數：

    live03  現場 SUMO（車少，講解用）   --sumocfg demo.sumocfg --scale 0.3 --pace
    live10  現場 SUMO（原車流）         --sumocfg demo.sumocfg --scale 1.0 --pace
    replay  重播事先算好的車流          --replay sumo/intersection_{a,b}/states.jsonl.gz --pace

每個預設都同時跑 A、B：
    .venv/bin/python -u ue/sumo_ue_sender.py --intersection {A,B} --interface uesimtun0 <預設參數>
工作目錄 ~/v2x-mec-fd，輸出「附加」寫 /tmp/sender_a.log、/tmp/sender_b.log（tail -f 照舊能看）：
每次啟動先寫一行「=== sender-ctl …」標頭，上一輪停止時印的 T_total 摘要會留在標頭之前；
進度與錯誤 log 只看最後一個標頭之後的內容。

資料流：
    面板（瀏覽器）→ Kong /mec/dash → VM1 mec-dash /api/sender/... → 本服務 192.168.113.132:5020

API（每個請求都要帶 X-Token，錯就 401）：
    GET  /status        目前預設、已跑幾秒、兩個 sender 的 PID／存活／進度（解析 log 的進度行），
                        以及「不是本服務啟動的」sumo_ue_sender 行程（例如有人在終端機手動開的）
    POST /start/{id}    先照 stop 的流程停掉所有 sender（含手動開的），再啟動該預設；回傳 status。
                        啟動後 2 秒內有 sender 死掉 → 停掉另一個、回 500 與 log 最後幾行
    POST /stop          停掉所有 sumo_ue_sender（含手動開的）：先只對 sender 送 SIGINT（讓它印完
                        T_total 摘要、送出最後一批端到端回報、TraCI 正常關掉 sumo），等最多 8 秒；
                        還在 → SIGTERM（整個 process group）→ 3 秒 → SIGKILL；
                        最後確認 sender 底下的 sumo 子行程也都結束（沒有就 SIGKILL）。回傳 status
    同時只允許一個 start／stop（另一個進行中回 409）。

sender 用 start_new_session=True 啟動（自己的 session／process group），systemd 用 KillMode=process：
sender-ctl 重啟時不會殺掉正在跑的 sender。本服務把自己啟動的 PID 記在狀態檔
（預設 /tmp/sender_ctl_state.json，重開機自然清掉），重啟後仍認得它們。

找「手動開的」sender：掃 /proc/*/cmdline，只認「python 執行 sumo_ue_sender.py
（或 -m ue.sumo_ue_sender）」的行程；bash -c "…sumo_ue_sender.py…"、pgrep、ssh 指令列等
都不算（不會比對到自己的 shell，見工作日誌 pgrep -f 的教訓）。

啟動（VM2，systemd 見 tools/install_sender_ctl.sh）：
    SENDER_CTL_TOKEN=… .venv/bin/python -m uvicorn ue.sender_ctl:app --host 192.168.113.132 --port 5020

環境變數：
    SENDER_CTL_TOKEN      權杖（必填；systemd 從 /etc/v2x/sender_ctl.env 讀）
    SENDER_CTL_ROOT       repo 路徑（sender 的工作目錄），預設本檔上一層
    SENDER_CTL_PYTHON     執行 sender 的 python，預設 <ROOT>/.venv/bin/python
    SENDER_CTL_INTERFACE  預設 uesimtun0
    SENDER_CTL_LOG_DIR    log 目錄，預設 /tmp
    SENDER_CTL_STATE      狀態檔，預設 /tmp/sender_ctl_state.json
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("sender_ctl")
logging.basicConfig(level=os.environ.get("SENDER_CTL_LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s [%(name)s] %(message)s")

ROOT = Path(os.environ.get("SENDER_CTL_ROOT", Path(__file__).resolve().parents[1]))
PYTHON = os.environ.get("SENDER_CTL_PYTHON", str(ROOT / ".venv" / "bin" / "python"))
INTERFACE = os.environ.get("SENDER_CTL_INTERFACE", "uesimtun0")
LOG_DIR = Path(os.environ.get("SENDER_CTL_LOG_DIR", "/tmp"))
STATE_FILE = Path(os.environ.get("SENDER_CTL_STATE", "/tmp/sender_ctl_state.json"))
NODES = ("A", "B")

SIGINT_WAIT_S = 8.0       # SIGINT 後最多等幾秒（sender 印摘要、送最後一批回報）
SIGTERM_WAIT_S = 3.0      # SIGTERM 後再等幾秒才 SIGKILL
CHILD_WAIT_S = 1.0        # sender 結束後，等 sumo 子行程自己結束幾秒
START_CHECK_S = 2.0       # 啟動後幾秒內死掉算啟動失敗
LOG_TAIL_BYTES = 16384

# 固定預設：id → 名稱、簡稱（面板用）、每個路口的參數
PRESETS: dict[str, dict[str, Any]] = {
    "live03": {"name": "現場 SUMO（車少，講解用）", "short": "現場 SUMO（車少）",
               "args": lambda n: ["--sumocfg", "demo.sumocfg", "--scale", "0.3", "--pace"]},
    "live10": {"name": "現場 SUMO（原車流）", "short": "現場 SUMO（原車流）",
               "args": lambda n: ["--sumocfg", "demo.sumocfg", "--scale", "1.0", "--pace"]},
    "replay": {"name": "重播事先算好的車流（車多、危險多）", "short": "重播車流",
               "args": lambda n: ["--replay", f"sumo/intersection_{n.lower()}/states.jsonl.gz", "--pace"]},
}

# sender 每 30 秒印一行：  sim 123.4s｜本步 18 台｜已送 12,345 筆｜倍速 0.99x｜回報 …
RUN_HEADER = "=== sender-ctl "
PROGRESS_RE = re.compile(r"sim ([\d.]+)s｜本步 (\d+) 台｜已送 ([\d,]+) 筆｜倍速 ([\d.]+)x")


def build_cmd(preset_id: str, node: str) -> list[str]:
    """某預設、某路口的 sender 指令。測試會把它換成假的長時間執行程式。"""
    return [PYTHON, "-u", "ue/sumo_ue_sender.py", "--intersection", node,
            "--interface", INTERFACE, *PRESETS[preset_id]["args"](node)]


def log_path(node: str) -> Path:
    return LOG_DIR / f"sender_{node.lower()}.log"


# ---------------------------------------------------------------- /proc 工具
def _read_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]


def _stat(pid: int) -> tuple[str, int, int, int] | None:
    """(狀態字元, ppid, pgid, 開始時間 jiffies)；行程不存在回 None。"""
    try:
        s = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    rest = s[s.rindex(")") + 2:].split()      # comm 可能含空白，從最後一個 ")" 之後切
    return rest[0], int(rest[1]), int(rest[2]), int(rest[19])


def _uid(pid: int) -> int | None:
    try:
        return os.stat(f"/proc/{pid}").st_uid
    except OSError:
        return None


def _all_pids() -> list[int]:
    return [int(p) for p in os.listdir("/proc") if p.isdigit()]


def pid_alive(pid: int, starttime: int | None = None) -> bool:
    """行程存在、不是殭屍，且（有給的話）開始時間相同（防 PID 被重用）。"""
    st = _stat(pid)
    if st is None or st[0] in ("Z", "X"):
        return False
    return starttime is None or st[3] == starttime


def is_sender_cmdline(argv: list[str]) -> bool:
    """這個指令列是不是「python 執行 sumo_ue_sender」。

    只看 argv[0] 是 python、且第一個非選項參數是 sumo_ue_sender.py（或 -m ue.sumo_ue_sender）。
    bash -c "… sumo_ue_sender.py …"、pgrep -fa sumo_ue_sender、ssh 指令列都不算。
    """
    if not argv or not os.path.basename(argv[0]).startswith("python"):
        return False
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "-m":
            return i + 1 < len(argv) and argv[i + 1] in ("ue.sumo_ue_sender", "sumo_ue_sender")
        if a in ("-c",):
            return False
        if a.startswith("-"):
            i += 1
            continue
        return os.path.basename(a) == "sumo_ue_sender.py"
    return False


def _intersection(argv: list[str]) -> str | None:
    for i, a in enumerate(argv):
        if a == "--intersection" and i + 1 < len(argv):
            return argv[i + 1].upper()
        if a.startswith("--intersection="):
            return a.split("=", 1)[1].upper()
    return None


def find_senders() -> dict[int, list[str]]:
    """同一使用者的所有 sumo_ue_sender 行程 {pid: argv}（不含本服務自己）。"""
    me, uid, out = os.getpid(), os.getuid(), {}
    for pid in _all_pids():
        if pid == me or _uid(pid) != uid:
            continue
        argv = _read_cmdline(pid)
        if is_sender_cmdline(argv) and pid_alive(pid):
            out[pid] = argv
    return out


def descendants(pids: list[int]) -> list[int]:
    """這些行程底下的所有子孫行程（例如 TraCI 啟動的 sumo）。"""
    children: dict[int, list[int]] = {}
    for p in _all_pids():
        st = _stat(p)
        if st:
            children.setdefault(st[1], []).append(p)
    out, todo = [], list(pids)
    while todo:
        for c in children.get(todo.pop(), []):
            out.append(c)
            todo.append(c)
    return out


def _stdout_file(pid: int) -> str | None:
    """手動開的 sender：stdout 若導向一般檔案，回傳路徑（才能解析進度）。"""
    try:
        target = os.readlink(f"/proc/{pid}/fd/1")
    except OSError:
        return None
    return target if target.startswith("/") and os.path.isfile(target) else None


def _current_run(text: str) -> str:
    """只留最後一個 sender-ctl 標頭之後的內容（同一個 log 檔裡上一輪的進度不算）。"""
    i = text.rfind(RUN_HEADER)
    return text if i < 0 else text[i:]


def parse_progress(path: str | Path | None) -> dict[str, Any] | None:
    """log 最後一行進度：sim_time、本步車數、已送筆數、倍速、這行距今幾秒（以檔案修改時間估）。"""
    if not path:
        return None
    try:
        p = Path(path)
        size = p.stat().st_size
        mtime = p.stat().st_mtime
        with open(p, "rb") as fh:
            fh.seek(max(0, size - LOG_TAIL_BYTES))
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return None
    hits = PROGRESS_RE.findall(_current_run(text))
    if not hits:
        return None
    sim, veh, sent, speed = hits[-1]
    return {"sim_time": float(sim), "vehicles": int(veh), "sent": int(sent.replace(",", "")),
            "speed": float(speed), "log_age_s": round(time.time() - mtime, 1)}


def log_tail(path: str | Path, lines: int = 12) -> list[str]:
    try:
        p = Path(path)
        with open(p, "rb") as fh:
            fh.seek(max(0, p.stat().st_size - LOG_TAIL_BYTES))
            return _current_run(fh.read().decode("utf-8", "replace")).splitlines()[-lines:]
    except OSError:
        return []


# ---------------------------------------------------------------- 狀態
class Controller:
    """本服務啟動的那組 sender。狀態存檔，sender-ctl 重啟後仍認得。"""

    def __init__(self, state_file: Path = STATE_FILE) -> None:
        self.state_file = state_file
        self.lock = asyncio.Lock()
        self.popens: dict[int, subprocess.Popen] = {}    # 本次行程啟動的（要 poll 收屍）
        self.state: dict[str, Any] | None = None         # {preset, started, procs: {A: {pid, starttime, log}}}
        self.last_stop: dict[str, Any] | None = None     # 最近一次停止的結果
        self.load()

    def load(self) -> None:
        try:
            self.state = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            self.state = None

    def save(self) -> None:
        if self.state is None:
            self.state_file.unlink(missing_ok=True)
            return
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False))
        os.replace(tmp, self.state_file)

    def _reap(self) -> None:
        for pid, p in list(self.popens.items()):
            if p.poll() is not None:
                del self.popens[pid]

    def own_alive(self) -> dict[str, bool]:
        self._reap()
        if not self.state:
            return {}
        return {n: pid_alive(i["pid"], i.get("starttime")) for n, i in self.state["procs"].items()}

    def status(self) -> dict[str, Any]:
        now = time.time()
        alive = self.own_alive()
        own_pids = set()
        senders = {}
        if self.state:
            for n, info in self.state["procs"].items():
                if alive.get(n):
                    own_pids.add(info["pid"])
                senders[n] = {"pid": info["pid"], "alive": alive.get(n, False), "log": info["log"],
                              "progress": parse_progress(info["log"])}
        manual = []
        for pid, argv in sorted(find_senders().items()):
            if pid in own_pids:
                continue
            out = _stdout_file(pid)
            manual.append({"pid": pid, "intersection": _intersection(argv),
                           "cmdline": " ".join(argv)[:300], "log": out,
                           "progress": parse_progress(out)})
        st = self.state or {}
        preset = st.get("preset")
        started = st.get("started")
        return {
            "preset": preset,
            "preset_name": PRESETS[preset]["name"] if preset in PRESETS else None,
            "preset_short": PRESETS[preset]["short"] if preset in PRESETS else None,
            "started_at": (datetime.fromtimestamp(started, timezone.utc).isoformat()
                           if started else None),
            "elapsed_s": round(now - started, 1) if started else None,
            "running": any(alive.values()),
            "senders": senders,
            "manual": manual,
            "busy": self.lock.locked(),
            "last_stop": self.last_stop,
            "presets": [{"id": k, "name": v["name"], "short": v["short"]} for k, v in PRESETS.items()],
        }

    async def stop_all(self) -> dict[str, Any]:
        """停掉所有 sumo_ue_sender（本服務啟動的＋手動開的）與它們底下的子行程。"""
        t0 = time.monotonic()
        targets: dict[int, int | None] = {}            # pid → 開始時間
        if self.state:
            for info in self.state["procs"].values():
                if pid_alive(info["pid"], info.get("starttime")):
                    targets[info["pid"]] = info.get("starttime")
        for pid in find_senders():
            st = _stat(pid)
            targets.setdefault(pid, st[3] if st else None)
        # 自己是 process group 組長的 sender（本服務啟動的）可以對整個 group 送訊號
        leaders = {p for p in targets if (_stat(p) or (None, None, None))[2] == p}
        kids = descendants(list(targets))
        kid_start = {k: (_stat(k) or (None, 0, 0, None))[3] for k in kids}
        result = {"targets": sorted(targets), "children": sorted(kids),
                  "sigint": [], "sigterm": [], "sigkill": [], "children_killed": []}

        def alive_targets():
            self._reap()
            return [p for p, s in targets.items() if pid_alive(p, s)]

        async def wait(sec):
            end = time.monotonic() + sec
            while alive_targets() and time.monotonic() < end:
                await asyncio.sleep(0.1)

        for p in alive_targets():                      # ① 只對 sender 本身 SIGINT
            _kill(p, signal.SIGINT)
            result["sigint"].append(p)
        await wait(SIGINT_WAIT_S)
        for p in alive_targets():                      # ② SIGTERM（組長就整個 group）
            _kill(p, signal.SIGTERM, group=p in leaders)
            result["sigterm"].append(p)
        await wait(SIGTERM_WAIT_S)
        for p in alive_targets():                      # ③ SIGKILL
            _kill(p, signal.SIGKILL, group=p in leaders)
            result["sigkill"].append(p)
        await wait(1.0)

        # ④ sumo 等子行程：sender 正常結束時 TraCI 會關掉 sumo；等一下，還在就 SIGKILL
        end = time.monotonic() + CHILD_WAIT_S
        while any(pid_alive(k, kid_start[k]) for k in kids) and time.monotonic() < end:
            await asyncio.sleep(0.1)
        for k in kids:
            if pid_alive(k, kid_start[k]):
                _kill(k, signal.SIGKILL)
                result["children_killed"].append(k)
        for g in leaders:                              # group 裡若還有別的行程，一起收掉
            try:
                os.killpg(g, signal.SIGKILL)
                result["children_killed"].append(f"pgid {g}")
            except (ProcessLookupError, PermissionError):
                pass
        await asyncio.sleep(0.1)
        self._reap()

        result["still_alive"] = alive_targets() + [k for k in kids if pid_alive(k, kid_start[k])]
        result["seconds"] = round(time.monotonic() - t0, 2)
        if result["targets"]:
            log.info("停止 sender：%s", result)
        if self.state and not any(self.own_alive().values()):
            self.state = None
            self.save()
        self.last_stop = {**result, "at": datetime.now(timezone.utc).isoformat()}
        return result

    def spawn(self, preset_id: str) -> None:
        procs = {}
        for n in NODES:
            lp = log_path(n)
            cmd = build_cmd(preset_id, n)
            with open(lp, "a", encoding="utf-8") as fh:
                fh.write(f"\n{RUN_HEADER}{datetime.now().isoformat(timespec='seconds')} "
                         f"預設 {preset_id}（{PRESETS[preset_id]['name']}）路口 {n}\n"
                         f"=== {' '.join(cmd)}\n")
                fh.flush()
                p = subprocess.Popen(cmd, cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=fh,
                                     stderr=subprocess.STDOUT, start_new_session=True)
            self.popens[p.pid] = p
            st = _stat(p.pid)
            procs[n] = {"pid": p.pid, "starttime": st[3] if st else None, "log": str(lp)}
            log.info("啟動 %s 路口 %s：pid %d", preset_id, n, p.pid)
        self.state = {"preset": preset_id, "started": time.time(), "procs": procs}
        self.save()


def _kill(pid: int, sig: int, group: bool = False) -> None:
    try:
        if group:
            os.killpg(pid, sig)
        else:
            os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


# ---------------------------------------------------------------- HTTP
CTL = Controller()
app = FastAPI(title="VM2 sender 控制服務", version="1.0")


@app.middleware("http")
async def check_token(request: Request, call_next):
    token = os.environ.get("SENDER_CTL_TOKEN", "")
    given = request.headers.get("x-token", "")
    if not token or not hmac.compare_digest(given.encode(), token.encode()):
        return JSONResponse({"detail": "權杖錯誤或未設定"}, status_code=401)
    return await call_next(request)


def _busy() -> None:
    if CTL.lock.locked():
        raise HTTPException(409, "另一個啟動／停止正在進行，請稍後再按")


@app.get("/status")
async def status() -> dict[str, Any]:
    return CTL.status()


@app.post("/stop")
async def stop() -> dict[str, Any]:
    _busy()
    async with CTL.lock:
        await CTL.stop_all()
    return CTL.status()


@app.post("/start/{preset_id}")
async def start(preset_id: str):
    if preset_id not in PRESETS:
        raise HTTPException(404, f"沒有這個預設：只有 {', '.join(PRESETS)}")
    _busy()
    async with CTL.lock:
        await CTL.stop_all()
        try:
            CTL.spawn(preset_id)
        except OSError as e:
            await CTL.stop_all()
            return JSONResponse({"detail": f"sender 啟動失敗：{e}", "status": CTL.status()},
                                status_code=500)
        await asyncio.sleep(START_CHECK_S)
        alive = CTL.own_alive()
        if not all(alive.values()):
            dead = [n for n, a in alive.items() if not a]
            tails = {n: log_tail(log_path(n)) for n in dead}
            await CTL.stop_all()                       # 不留半套（只剩一個路口在跑）
            return JSONResponse({"detail": f"sender 啟動後 {START_CHECK_S:g} 秒內結束：路口 {'、'.join(dead)}",
                                 "log_tail": tails, "status": CTL.status()}, status_code=500)
    return CTL.status()


if __name__ == "__main__":       # 方便手動測：python ue/sender_ctl.py
    import uvicorn
    uvicorn.run(app, host=os.environ.get("SENDER_CTL_HOST", "192.168.113.132"),
                port=int(os.environ.get("SENDER_CTL_PORT", "5020")))
