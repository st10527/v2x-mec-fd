"""V2X 車機示意：筆電橋接程式（面板 → USB → Pico 2 W）。

在筆電上執行。從面板（經 SSH 通道 http://localhost:8080/mec/dash）讀一台車的警示等級，
經 USB 序列埠送給 Pico，Pico 用燈號顯示。Pico 端程式是同資料夾的 main.py。

三種模式：
  focus（預設）面板「單車視角」選的車：讀 GET /api/focus（面板選車時由瀏覽器回報）
  auto          不用選車：讀 GET /api/live，自動跟隨下一台變成注意／危險的車
  demo          不連網：綠 → 黃 → 紅 輪流，測接線用

用法（先開通道：ssh -N -L 8080:172.16.6.100:80 <可連到 VM1 的 SSH 主機>）：
  python bridge.py                     # focus
  python bridge.py --mode auto --node A
  python bridge.py --mode demo
  python bridge.py --port COM6         # 自動找不到 Pico 時指定

需要 pyserial（pip install pyserial）。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

import serial
import serial.tools.list_ports

PICO_VID = 0x2E8A                     # Raspberry Pi（MicroPython 的 USB 序列埠）
LEVEL_NAME = {-1: "—", 0: "安全", 1: "注意", 2: "危險"}
STALE_S = 3.0                         # 面板超過這麼久沒回報選的車，就當作沒有選


# ---------------------------------------------------------------- Pico

class Pico:
    """管理 USB 連線：拔掉會自動重連，送出等級並量 @OK 往返時間。"""

    def __init__(self, port: str | None):
        self.want_port = port
        self.ser: serial.Serial | None = None
        self.port = None
        self.sent_at: float | None = None
        self.rtt_ms: float | None = None
        self.buf = b""

    def find_port(self) -> str | None:
        if self.want_port:
            return self.want_port
        for p in serial.tools.list_ports.comports():
            if p.vid == PICO_VID:
                return p.device
        return None

    def ensure(self) -> bool:
        if self.ser is not None:
            return True
        port = self.find_port()
        if port is None:
            return False
        try:
            self.ser = serial.Serial(port, 115200, timeout=0, write_timeout=0.5)
            self.port = port
            return True
        except serial.SerialException:
            self.ser = None
            return False

    def drop(self):
        try:
            if self.ser:
                self.ser.close()
        finally:
            self.ser, self.port = None, None

    def send_level(self, level: int, vid: str | None):
        if not self.ensure():
            return
        try:
            tag = (" " + vid.replace(" ", "_")) if vid else ""
            self.ser.write(f"@LV {level}{tag}\n".encode())
            self.sent_at = time.perf_counter()
        except (serial.SerialException, OSError):
            self.drop()
            return
        deadline = time.perf_counter() + 0.1     # 當場等 @OK，往返時間才準
        while self.sent_at is not None and time.perf_counter() < deadline and self.ser is not None:
            self.poll()
            time.sleep(0.001)

    def poll(self):
        """讀 Pico 的回覆（@OK），算往返時間。"""
        if self.ser is None:
            return
        try:
            self.buf += self.ser.read(256)
        except (serial.SerialException, OSError):
            self.drop()
            return
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            if line.startswith(b"@OK") and self.sent_at is not None:
                self.rtt_ms = (time.perf_counter() - self.sent_at) * 1000
                self.sent_at = None


# ---------------------------------------------------------------- 等級來源

def get_json(url: str, timeout: float = 1.0) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


class FocusSource:
    """面板單車視角選的車：GET /api/focus。"""

    def __init__(self, base: str):
        self.url = base.rstrip("/") + "/api/focus"

    def read(self) -> tuple[int, str | None, str]:
        d = get_json(self.url)
        level, vid = int(d.get("level", -1)), d.get("vid")
        age = d.get("age_s")
        if vid is None or level < 0:
            return -1, None, "面板沒有選車"
        if age is None or age > STALE_S:
            return -1, None, f"面板 {age if age is not None else '?'} 秒沒回報（分頁關了？）"
        where = {"live": "即時", "replay": "歷史回放", "fdcompare": "協同對照"}.get(d.get("mode"), d.get("mode") or "")
        auto = "自動跟隨・" if d.get("auto") else ""
        return level, vid, f"{auto}{where} 路口 {d.get('node', '?')}"


class AutoSource:
    """自動跟隨：讀 /api/live。目前跟的車還在就繼續跟；它是安全、別台變成注意／危險就換過去。"""

    def __init__(self, base: str, node: str, basis: str):
        self.url = base.rstrip("/") + "/api/live"
        self.node = node.upper()
        self.key = "level_model" if basis == "model" else "level_max"
        self.vid: str | None = None
        self.alert_t = 0.0                # 目前跟的車最後一次是注意／危險的時間
        self.stick_s = 3.0                # 被警示過的車至少再跟這麼久才換，畫面才不會一直跳

    def read(self) -> tuple[int, str | None, str]:
        d = get_json(self.url)
        now = time.time()
        cars = [v for v in d.get("vehicles", [])
                if self.node == "ANY" or str(v.get("node")).upper() == self.node]
        if not cars:
            self.vid = None
            return -1, None, "路口沒有車（sender 還沒開？）"
        lv = {str(v["vehicle_id"]): int(v.get(self.key, v.get("level", 0)) or 0) for v in cars}
        worst = max(lv, key=lambda k: lv[k])
        if self.vid not in lv or (lv[self.vid] == 0 and lv[worst] > 0 and now - self.alert_t > self.stick_s):
            self.vid = worst
        if lv[self.vid] > 0:
            self.alert_t = now
        return lv[self.vid], self.vid, f"自動跟隨 路口 {self.node}（{len(cars)} 台）"


class DemoSource:
    def __init__(self):
        self.t0 = time.time()

    def read(self) -> tuple[int, str | None, str]:
        lv = int((time.time() - self.t0) // 2) % 3
        return lv, "DEMO", "示範：綠 → 黃 → 紅"


# ---------------------------------------------------------------- 主迴圈

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="V2X 車機示意：面板 → Pico 2 W")
    ap.add_argument("--mode", choices=["focus", "auto", "demo"], default="focus")
    ap.add_argument("--base", default="http://localhost:8080/mec/dash", help="面板網址（經 SSH 通道）")
    ap.add_argument("--node", default="A", help="auto 模式跟哪個路口：A、B 或 any")
    ap.add_argument("--basis", choices=["model", "max"], default="model",
                    help="auto 模式的判斷依據：model＝純 AI 模型（預設），max＝AI＋TTC 規則")
    ap.add_argument("--port", help="Pico 的序列埠（例如 COM6）；不給就自動找")
    ap.add_argument("--interval", type=float, default=0.2, help="多久讀一次面板（秒）")
    ap.add_argument("--hold", type=float, default=1.5,
                    help="注意／危險至少亮幾秒（MEC 的危險常只出現一瞬間，太短肉眼看不到）")
    ap.add_argument("--duration", type=float, default=0, help="跑幾秒後結束（0＝一直跑，測試用）")
    a = ap.parse_args(argv)

    src = {"focus": lambda: FocusSource(a.base),
           "auto": lambda: AutoSource(a.base, a.node, a.basis),
           "demo": DemoSource}[a.mode]()
    pico = Pico(a.port)
    last_sent: tuple[int, str | None] | None = None
    last_send_t = 0.0
    shown_level, shown_vid, hold_until = -1, None, 0.0
    t_end = time.time() + a.duration if a.duration else None
    print(f"模式 {a.mode}｜面板 {a.base}｜Ctrl+C 結束")

    try:
        while t_end is None or time.time() < t_end:
            try:
                level, vid, note = src.read()
            except urllib.error.HTTPError as e:
                level, vid = -1, None
                note = ("面板還沒有 /api/focus（單車視角還沒部署），可改用 --mode auto"
                        if e.code == 404 and a.mode == "focus" else f"面板回 HTTP {e.code}")
            except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                level, vid, note = -1, None, "連不到面板（SSH 通道開了嗎？）"

            now = time.time()
            # 保持：注意／危險至少亮 --hold 秒；等級升高或換車就立刻更新
            if vid != shown_vid or level > shown_level or now >= hold_until:
                shown_level, shown_vid = level, vid
                if level >= 1:
                    hold_until = now + a.hold
            level, vid = shown_level, shown_vid
            # 等級或車子變了立刻送；沒變每 1 秒重送一次當心跳（Pico 3 秒沒收到就熄燈）
            if (level, vid) != last_sent or now - last_send_t >= 1.0:
                pico.send_level(level, vid)
                last_sent, last_send_t = (level, vid), now
            pico.poll()

            usb = f"Pico {pico.port}" if pico.port else "Pico 沒接上"
            rtt = f" {pico.rtt_ms:.0f} ms" if pico.rtt_ms is not None and pico.port else ""
            line = f"{LEVEL_NAME[level]:<2}  {vid or '':<18} {note}｜{usb}{rtt}"
            sys.stdout.write("\r" + line[:110].ljust(110))
            sys.stdout.flush()
            time.sleep(a.interval)
    except KeyboardInterrupt:
        pass
    finally:
        pico.send_level(-1, None)          # 結束時熄燈
        pico.drop()
        print("\n已結束，Pico 熄燈。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
