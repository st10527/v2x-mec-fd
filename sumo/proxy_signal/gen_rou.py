#!/usr/bin/env python3
"""產生路口 C 的 traffic.rou.xml（每入口流量為參數，左右轉比例固定）。用法：python gen_rou.py 600"""
import sys
q = int(sys.argv[1]) if len(sys.argv) > 1 else 600
st, lt = round(q * 0.7), round(q * 0.15)
rt = q - st - lt
dirs = {"N": ("C2S", "C2E", "C2W", "北方進來（往南開）"), "S": ("C2N", "C2W", "C2E", "南方進來（往北開）"),
        "E": ("C2W", "C2S", "C2N", "東方進來（往西開）"), "W": ("C2E", "C2N", "C2S", "西方進來（往東開）")}
out = [f'''<?xml version="1.0" encoding="UTF-8"?>
<!-- 路口 C（proxy_signal）的車種與車流（2026-11-28 場域轉移實驗，由 gen_rou.py {q} 產生）

     駕駛參數：刻意「完全沿用路口 A 的 vType」（mixA：carA／truckA 的 accel、decel、sigma、tau、minGap、speedFactor，
     小客車 90%、大車 10%），讓 C 與 A 的差別主要來自路口本身（1 車道、40 km/h、週期 90 秒、中等流量）。
     每入口 {q} 輛/小時 = 直行 {st} + 左轉 {lt} + 右轉 {rt}；單車道、左轉車與對向直行為許可式（綠燈小寫 g）交叉。 -->
<routes>
    <vTypeDistribution id="mixA">
        <vType id="carA"   vClass="passenger" probability="0.9"
               accel="2.6" decel="4.5" sigma="0.7" tau="0.6" minGap="1.5"
               speedFactor="normc(1.15,0.10,0.80,1.50)"/>
        <vType id="truckA" vClass="truck"     probability="0.1"
               accel="1.3" decel="4.0" sigma="0.6" tau="0.8" minGap="2.0"
               speedFactor="normc(1.05,0.10,0.80,1.30)"/>
    </vTypeDistribution>
''']
for d, (s, l, r, zh) in dirs.items():
    out.append(f"    <!-- 從{zh} -->")
    for name, to, v in (("straight", s, st), ("left", l, lt), ("right", r, rt)):
        out.append(f'    <flow id="{d}_{name}" type="mixA" from="{d}2C" to="{to}" begin="0" end="3700" '
                   f'vehsPerHour="{v}" departLane="best" departSpeed="max"/>')
out.append("</routes>\n")
open(__file__.replace("gen_rou.py", "traffic.rou.xml"), "w", encoding="utf-8").write("\n".join(out))
print(f"traffic.rou.xml：每入口 {q}（直 {st}／左 {lt}／右 {rt}）")
