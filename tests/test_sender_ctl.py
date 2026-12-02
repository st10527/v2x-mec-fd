"""VM2 sender 控制服務 ue/sender_ctl.py 的測試（待處理 #23）。

不跑真的 sender／SUMO：把預設的指令換成假的長時間執行程式
（暫存資料夾裡一個也叫 sumo_ue_sender.py 的小程式），它：
  * 每 0.2 秒印一行跟 sender 同格式的進度行
  * 底下開一個子行程（假裝是 TraCI 啟動的 sumo），收到 SIGINT 時故意不關它
  * 收到 SIGINT 時印「送出 N 筆」摘要再結束
測 start／status／stop、start 時先停舊的、SIGINT 後摘要有寫、子行程被收掉、權杖錯 401、
未知 id 404、啟動即死的錯誤回報、手動開的 sender 偵測與停止、不會比對到自己、服務重啟後仍認得。
在開發機或 Docker 跑（bash deploy/run_tests.sh）。
"""
from __future__ import annotations

import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP = pathlib.Path(tempfile.mkdtemp(prefix="sender_ctl_test_"))
TOKEN = "test-token-123"
os.environ["SENDER_CTL_TOKEN"] = TOKEN
os.environ["SENDER_CTL_LOG_DIR"] = str(TMP)
os.environ["SENDER_CTL_STATE"] = str(TMP / "state.json")
os.environ["SENDER_CTL_LOG_LEVEL"] = "WARNING"

from fastapi.testclient import TestClient          # noqa: E402
import ue.sender_ctl as S                          # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  — {detail}" if detail and not cond else ""))


FAKE = TMP / "fake" / "sumo_ue_sender.py"
FAKE.parent.mkdir()
FAKE.write_text(r'''
import subprocess, sys, time
node = sys.argv[sys.argv.index("--intersection") + 1]
kid = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])   # 假 sumo
print(f"假 sender {node} 子行程 {kid.pid}", flush=True)
sent, t0, i = 0, time.time(), 0
try:
    while True:
        i += 1
        sent += 7
        print(f"  sim {i * 0.1:.1f}s｜本步 {3 if node == 'A' else 2} 台｜已送 {sent:,} 筆｜倍速 0.99x", flush=True)
        time.sleep(0.2)
except KeyboardInterrupt:
    pass
print(f"\n送出 {sent:,} 筆（失敗 0）耗時 {time.time() - t0:.1f}s", flush=True)
''')

DEAF = TMP / "deaf" / "sumo_ue_sender.py"          # 不理 SIGINT 的 sender（測 SIGTERM 升級）
DEAF.parent.mkdir()
DEAF.write_text("import signal, time\nsignal.signal(signal.SIGINT, signal.SIG_IGN)\n"
                "print('  sim 1.0s｜本步 1 台｜已送 1 筆｜倍速 1.00x', flush=True)\ntime.sleep(600)\n")


def fake_cmd(preset_id, node):
    return [sys.executable, "-u", str(FAKE), "--intersection", node, "--preset", preset_id]


S.build_cmd = fake_cmd
c = TestClient(S.app)
H = {"X-Token": TOKEN}


def wait_until(fn, sec=5.0):
    end = time.time() + sec
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.1)
    return False


print("\n[sender_ctl] 指令列比對")
check("python 執行 sumo_ue_sender.py → 是",
      S.is_sender_cmdline([".venv/bin/python", "-u", "ue/sumo_ue_sender.py", "--intersection", "A"]))
check("python3 -m ue.sumo_ue_sender → 是", S.is_sender_cmdline(["python3", "-m", "ue.sumo_ue_sender"]))
check("bash -c '… sumo_ue_sender.py' → 否",
      not S.is_sender_cmdline(["bash", "-c", "cd ~/v2x-mec-fd && python ue/sumo_ue_sender.py"]))
check("pgrep -fa sumo_ue_sender → 否", not S.is_sender_cmdline(["pgrep", "-fa", "sumo_ue_sender"]))
check("python -c '…sumo_ue_sender.py…' → 否",
      not S.is_sender_cmdline(["python", "-c", "x='sumo_ue_sender.py'"]))
check("ssh 指令列 → 否", not S.is_sender_cmdline(["ssh", "v2x@vm2", "python ue/sumo_ue_sender.py"]))
check("python 執行 sender_ctl → 否", not S.is_sender_cmdline(["python", "-m", "uvicorn", "ue.sender_ctl:app"]))
REAL = [S.PYTHON, "-u", "ue/sumo_ue_sender.py", "--intersection", "A", "--interface", S.INTERFACE,
        *S.PRESETS["replay"]["args"]("A")]
check("真正的預設指令會被認出來", S.is_sender_cmdline(REAL), " ".join(REAL))
check("replay 預設 B 用 intersection_b", S.PRESETS["replay"]["args"]("B")[1] == "sumo/intersection_b/states.jsonl.gz")
check("預設都不用 --realtime、都有 --pace",
      all("--pace" in v["args"]("A") and "--realtime" not in v["args"]("A") for v in S.PRESETS.values()))

print("\n[sender_ctl] 權杖與白名單")
check("沒帶權杖 401", c.get("/status").status_code == 401)
check("權杖錯 401", c.get("/status", headers={"X-Token": "wrong"}).status_code == 401)
check("POST 權杖錯 401", c.post("/start/live03", headers={"X-Token": "x"}).status_code == 401)
check("未知 id 404", c.post("/start/rm-rf", headers=H).status_code == 404)
r = c.get("/status", headers=H)
check("status（沒在跑）", r.status_code == 200 and r.json()["running"] is False and r.json()["preset"] is None,
      r.text[:200])

# 有 bash -c 包著 sumo_ue_sender.py 字串的 shell 在跑 → 不能被當成 sender
shell = subprocess.Popen(["bash", "-c", "sleep 30; : python ue/sumo_ue_sender.py --intersection A"])
time.sleep(0.2)
check("bash -c 外殼不會被當成手動 sender", shell.pid not in S.find_senders(), str(S.find_senders()))
check("不會比對到自己", os.getpid() not in S.find_senders())

print("\n[sender_ctl] start live03 → status")
r = c.post("/start/live03", headers=H)
j = r.json()
check("start 200", r.status_code == 200, r.text[:300])
check("預設 live03、名稱對", j.get("preset") == "live03" and j.get("preset_short") == "現場 SUMO（車少）")
check("兩個 sender 都活著", all(j["senders"][n]["alive"] for n in "AB"), str(j.get("senders")))
check("自己啟動的不算手動", j["manual"] == [], str(j["manual"]))
pids1 = {n: j["senders"][n]["pid"] for n in "AB"}
check("sender 在自己的 process group", all(os.getpgid(p) == p for p in pids1.values()))
time.sleep(0.5)
j = c.get("/status", headers=H).json()
pa = j["senders"]["A"]["progress"]
check("解析進度行（A 3 台、0.99×）", pa and pa["vehicles"] == 3 and pa["speed"] == 0.99 and pa["sent"] > 0, str(pa))
check("elapsed_s ≥ 2", j["elapsed_s"] >= 2, str(j["elapsed_s"]))
check("log 第一行寫明預設", "預設 live03" in pathlib.Path(j["senders"]["B"]["log"]).read_text())
kids1 = S.descendants(list(pids1.values()))
check("假 sumo 子行程有起來", len(kids1) == 2, str(kids1))

print("\n[sender_ctl] 服務重啟後仍認得自己啟動的 sender")
S.CTL.popens.clear()                                 # 模擬新行程：記憶體裡沒有 Popen
old_ctl = S.CTL
S.CTL = S.Controller()
j = c.get("/status", headers=H).json()
check("重啟後 preset 還在、不算手動", j["preset"] == "live03" and j["manual"] == [] and j["running"], str(j)[:300])
S.CTL = old_ctl

print("\n[sender_ctl] start replay（先停 live03）")
r = c.post("/start/replay", headers=H)
j = r.json()
check("start replay 200", r.status_code == 200, r.text[:300])
check("預設換成 replay", j["preset"] == "replay")
check("舊的 live03 sender 都結束", not any(S.pid_alive(p) for p in pids1.values()))
check("舊的假 sumo 子行程被收掉", not any(S.pid_alive(k) for k in kids1), str(kids1))
log_a = (TMP / "sender_a.log").read_text()
check("新 log 是 replay 的", "預設 replay" in log_a)
check("log 是附加：上一輪 live03 的 SIGINT 摘要還在", "預設 live03" in log_a
      and log_a.index("（失敗 0）") < log_a.index("預設 replay"), log_a[-300:])
fake_log = TMP / "parse.log"
fake_log.write_text("=== sender-ctl x 預設 live03\n  sim 9.0s｜本步 9 台｜已送 99 筆｜倍速 0.50x\n送出 99 筆\n"
                    "\n=== sender-ctl y 預設 replay\n=== cmd\n")
check("新一輪還沒印進度 → 不拿上一輪的進度", S.parse_progress(fake_log) is None, str(S.parse_progress(fake_log)))
check("錯誤 log 只取這一輪", S.log_tail(fake_log)[0].startswith("=== sender-ctl y"), str(S.log_tail(fake_log)))
ls = S.CTL.last_stop
check("舊 sender 是用 SIGINT 停的（沒升級 SIGTERM）", ls and set(ls["sigint"]) == set(pids1.values())
      and not ls["sigterm"], str(ls))
check("子行程數 = 2 且有被收掉", ls and len(ls["children"]) == 2 and len(ls["children_killed"]) >= 2, str(ls))

print("\n[sender_ctl] stop：SIGINT 後摘要有寫")
pids2 = {n: j["senders"][n]["pid"] for n in "AB"}
time.sleep(0.5)
r = c.post("/stop", headers=H)
j = r.json()
check("stop 200、沒在跑", r.status_code == 200 and not j["running"] and j["preset"] is None, r.text[:200])
check("sender 都結束", not any(S.pid_alive(p) for p in pids2.values()))
for n in "ab":
    txt = (TMP / f"sender_{n}.log").read_text()
    check(f"sender_{n}.log 有 SIGINT 後的摘要", "送出 " in txt and "（失敗 0）" in txt, txt[-200:])
check("停止花不到 3 秒（SIGINT 就結束）", S.CTL.last_stop["seconds"] < 3, str(S.CTL.last_stop["seconds"]))
check("狀態檔已清掉", not (TMP / "state.json").exists())

print("\n[sender_ctl] 手動開的 sender")
lf = open(TMP / "manual.log", "w")
manual = subprocess.Popen([sys.executable, "-u", str(FAKE), "--intersection", "B"], stdout=lf,
                          stderr=subprocess.STDOUT)
time.sleep(0.6)
j = c.get("/status", headers=H).json()
m = [x for x in j["manual"] if x["pid"] == manual.pid]
check("status 列出手動 sender", len(m) == 1 and m[0]["intersection"] == "B", str(j["manual"]))
check("手動 sender 的進度從它的 stdout 檔解析", m and m[0]["progress"] and m[0]["progress"]["vehicles"] == 2,
      str(m))
check("bash 外殼仍不在手動清單", all(x["pid"] != shell.pid for x in j["manual"]))
manual_kids = S.descendants([manual.pid])
r = c.post("/stop", headers=H)
check("stop 停掉手動 sender", wait_until(lambda: manual.poll() is not None, 3) and r.json()["manual"] == [],
      r.text[:200])
check("手動 sender 的子行程也收掉", not any(S.pid_alive(k) for k in manual_kids), str(manual_kids))
check("手動 sender 的摘要也有寫", "送出 " in (TMP / "manual.log").read_text())
check("bash 外殼沒被殺", shell.poll() is None)
lf.close()

print("\n[sender_ctl] 不理 SIGINT 的 sender → 升級 SIGTERM")
S.build_cmd = lambda p, n: [sys.executable, "-u", str(DEAF), "--intersection", n]
S.SIGINT_WAIT_S = 1.0
r = c.post("/start/live10", headers=H)
check("start live10 200", r.status_code == 200, r.text[:200])
pids3 = [r.json()["senders"][n]["pid"] for n in "AB"]
r = c.post("/stop", headers=H)
ls = S.CTL.last_stop
check("SIGINT 沒用 → SIGTERM 停掉", set(ls["sigterm"]) == set(pids3) and not ls["still_alive"], str(ls))
check("deaf sender 都結束", not any(S.pid_alive(p) for p in pids3))

print("\n[sender_ctl] 啟動即死 → 500 與 log 最後幾行")
S.build_cmd = lambda p, n: ([sys.executable, "-c", "print('找不到 traci：boom'); raise SystemExit(2)"] if n == "B"
                            else fake_cmd(p, n))
r = c.post("/start/live03", headers=H)
j = r.json()
check("回 500", r.status_code == 500, r.text[:200])
check("錯誤訊息指出路口 B", "B" in j.get("detail", ""), str(j.get("detail")))
check("附 log 最後幾行", any("boom" in line for line in j.get("log_tail", {}).get("B", [])), str(j.get("log_tail")))
check("不留半套：A 也被停掉", not j["status"]["running"] and not S.find_senders(), str(S.find_senders()))

print("\n[sender_ctl] 同時只允許一個操作")
import asyncio                                      # noqa: E402


# TestClient 在別的執行緒跑 app；這裡直接檢查 _busy() 的行為
async def _busy_check():
    await S.CTL.lock.acquire()
    try:
        S._busy()
        return False
    except S.HTTPException as e:
        return e.status_code == 409
    finally:
        S.CTL.lock.release()

S.CTL.lock = asyncio.Lock()
check("鎖住時回 409", asyncio.run(_busy_check()))

shell.kill()
shell.wait()
print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
