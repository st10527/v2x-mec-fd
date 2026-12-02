# V2X 車機示意：Pico 2 W（MicroPython）
#
# 筆電上的程式經 USB 序列埠送一行一個指令，Pico 用 LCD 1602 與 LED 顯示「這台車」的等級。
# 這是車機示意：等級來自面板（MEC 的推論結果），不是 Pico 自己經 5G 收到的。
#
# 指令（每行一個，結尾換行）：
#   @LV 0 [車號]   安全 → 綠燈，LCD「SAFE」
#   @LV 1 [車號]   注意 → 黃燈，LCD「CAUTION」，背光慢閃
#   @LV 2 [車號]   危險 → 紅燈，LCD「!!! DANGER !!!」，背光快閃
#   @LV -1         沒有選車 → LED 全滅，LCD 提示去面板選車
#   @PING          心跳（只表示筆電還連著）
# Pico 每收到一個 @LV 就回一行「@OK 等級 毫秒」，筆電可以拿來量往返時間。
# 超過 TIMEOUT_MS 沒收到任何指令 → LED 全滅，LCD 顯示 NO LINK，板載 LED 短閃。
#
# LCD 1602（背面 I2C 轉接板，4 支腳）接線：
#   VCC → VBUS（5V，Pico 第 40 腳）   GND → GND
#   SDA → GP4（第 6 腳）              SCL → GP5（第 7 腳）
#   沒有字或只有一排黑方塊：轉 I2C 板上的藍色可調電阻調對比。
#   位址自動偵測（PCF8574 通常 0x27、PCF8574A 通常 0x3F）；沒接 LCD 也能照常用 LED。
#
# 板載 LED（沒接外接元件也看得出狀態）：
#   恆亮＝安全、慢閃（1 秒一次）＝注意、快閃（0.2 秒一次）＝危險、每 2 秒短閃一下＝斷線
#
# 存成 Pico 上的 main.py，插電就會自動執行。用 mpremote / Thonny 按 Ctrl-C 可以停下來改程式。

import sys
import time
import select
from machine import Pin, I2C

# ===================== 接線設定 =====================
PIN_GREEN = 13       # GP13 → 綠燈（串 220–330 Ω 電阻到 GND）；沒接 LED 也沒關係
PIN_YELLOW = 14      # GP14 → 黃燈
PIN_RED = 15         # GP15 → 紅燈
PIN_BUZZER = None    # 有源蜂鳴器接哪支腳；沒有就保持 None
LCD_SDA = 4          # GP4
LCD_SCL = 5          # GP5
LCD_BLINK = True     # 注意／危險時背光閃爍；覺得太吵改成 False
TIMEOUT_MS = 3000    # 多久沒收到指令就當作斷線
# ===================================================


class LCD1602:
    """HD44780 經 PCF8574 I2C 轉接板（4-bit 模式）。P0=RS P1=RW P2=E P3=背光 P4–P7=D4–D7。"""
    RS = 0x01
    EN = 0x04
    BL = 0x08

    def __init__(self, i2c, addr):
        self.i2c = i2c
        self.addr = addr
        self.bl = self.BL
        time.sleep_ms(50)
        for _ in range(3):
            self._write4(0x30)
            time.sleep_ms(5)
        self._write4(0x20)          # 切到 4-bit
        self._cmd(0x28)             # 2 行、5x8 字型
        self._cmd(0x08)             # 顯示關
        self._cmd(0x01)             # 清除
        time.sleep_ms(2)
        self._cmd(0x06)             # 游標往右
        self._cmd(0x0C)             # 顯示開、無游標
        self.lines = [None, None]

    def _out(self, b):
        self.i2c.writeto(self.addr, bytes([b]))

    def _write4(self, b):
        self._out(b | self.bl | self.EN)
        self._out((b | self.bl) & ~self.EN)

    def _send(self, val, rs):
        self._write4((val & 0xF0) | rs)
        self._write4(((val << 4) & 0xF0) | rs)

    def _cmd(self, c):
        self._send(c, 0)

    def backlight(self, on):
        bl = self.BL if on else 0
        if bl != self.bl:
            self.bl = bl
            self._out(bl)

    def show(self, row, text):
        text = (text + " " * 16)[:16]
        if self.lines[row] == text:      # 沒變就不重寫，避免閃爍、也省時間
            return
        self.lines[row] = text
        self._cmd(0x80 | (0x40 if row else 0x00))
        for ch in text:
            o = ord(ch)
            self._send(o if 32 <= o < 127 else 0x3F, self.RS)


def open_lcd():
    try:
        i2c = I2C(0, sda=Pin(LCD_SDA), scl=Pin(LCD_SCL), freq=100000)
        found = [a for a in i2c.scan() if 0x20 <= a <= 0x27 or 0x38 <= a <= 0x3F]
        if not found:
            return None, None
        return LCD1602(i2c, found[0]), found[0]
    except OSError:
        return None, None


onboard = Pin("LED", Pin.OUT)
green = Pin(PIN_GREEN, Pin.OUT, value=0)
yellow = Pin(PIN_YELLOW, Pin.OUT, value=0)
red = Pin(PIN_RED, Pin.OUT, value=0)
buzzer = Pin(PIN_BUZZER, Pin.OUT, value=0) if PIN_BUZZER is not None else None
lcd, lcd_addr = open_lcd()

level = -1           # -1 = 沒有選車 / 斷線
vid = ""             # 目前這台車的車號
last_rx = None       # 最後一次收到指令的時間
beep_until = 0


def set_lamps(lv):
    green.value(1 if lv == 0 else 0)
    yellow.value(1 if lv == 1 else 0)
    red.value(1 if lv == 2 else 0)


def connected(now):
    return last_rx is not None and time.ticks_diff(now, last_rx) < TIMEOUT_MS


def handle(line, now):
    global level, vid, last_rx, beep_until
    parts = line.split()
    if not parts:
        return
    cmd = parts[0]
    if cmd == "@PING":
        last_rx = now
    elif cmd == "@LV" and len(parts) >= 2:
        try:
            lv = int(parts[1])
        except ValueError:
            return
        if lv not in (-1, 0, 1, 2):
            return
        last_rx = now
        if lv == 2 and level != 2:
            beep_until = time.ticks_add(now, 500)   # 剛變成危險時響 0.5 秒
        level = lv
        vid = parts[2] if len(parts) >= 3 else ""
        set_lamps(lv)
        sys.stdout.write("@OK %d %d\n" % (lv, now))


def onboard_pattern(now):
    if not connected(now):
        return (now % 2000) < 80            # 斷線：每 2 秒短閃
    if level == 0:
        return True                          # 安全：恆亮
    if level == 1:
        return (now % 1000) < 500            # 注意：慢閃
    if level == 2:
        return (now % 200) < 100             # 危險：快閃
    return (now % 2000) < 80                 # 沒有選車：跟斷線一樣短閃


def lcd_text(now):
    if last_rx is None:
        return "V2X CAR DEMO", "waiting laptop"
    if not connected(now):
        return "NO LINK", "check bridge.py"
    if level == 0:
        return "SAFE", vid
    if level == 1:
        return "CAUTION", vid
    if level == 2:
        return "!!! DANGER !!!", vid
    return "NO CAR SELECTED", "pick on panel"


def lcd_backlight(now):
    if not LCD_BLINK or not connected(now):
        return True
    if level == 1:
        return (now % 1000) < 700            # 注意：慢閃（亮 0.7 秒、暗 0.3 秒）
    if level == 2:
        return (now % 300) < 180             # 危險：快閃
    return True


def update_lcd(now):
    global lcd
    if lcd is None:
        return
    try:
        top, bottom = lcd_text(now)
        lcd.show(0, top)
        lcd.show(1, bottom)
        lcd.backlight(lcd_backlight(now))
    except OSError:
        lcd = None                           # 線鬆了：先停用 LCD，LED 照常


def main():
    global level
    poll = select.poll()
    poll.register(sys.stdin, select.POLLIN)
    buf = ""
    sys.stdout.write("@HELLO v2x-car 2 lcd=%s\n" % (hex(lcd_addr) if lcd_addr else "none"))
    while True:
        now = time.ticks_ms()
        while poll.poll(0):
            ch = sys.stdin.read(1)
            if ch in ("\n", "\r"):
                if buf:
                    handle(buf.strip(), now)
                buf = ""
            elif len(buf) < 120:
                buf += ch
        if not connected(now) and level != -1:
            level = -1
            set_lamps(-1)
        if buzzer is not None:
            buzzer.value(1 if time.ticks_diff(beep_until, now) > 0 else 0)
        onboard.value(1 if onboard_pattern(now) else 0)
        update_lcd(now)
        time.sleep_ms(10)


main()
