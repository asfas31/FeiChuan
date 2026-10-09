# -*- coding: utf-8 -*-
"""用 Chrome 无头模式截图验证 UI（用完即删）
不安装任何依赖，直接调用本机 Chrome。
"""
import os
import subprocess
import sys
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
# 本脚本位于「工具」子目录，截图统一输出到项目根的「截图」目录
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "截图")
os.makedirs(OUT, exist_ok=True)

# (名称, URL, 宽, 高)
SHOTS = [
    ("main-desktop", "http://127.0.0.1:8765/", 1440, 1000),
    ("main-tablet", "http://127.0.0.1:8765/", 768, 1100),
    ("main-mobile", "http://127.0.0.1:8765/", 375, 900),
    ("main-narrow", "http://127.0.0.1:8765/", 320, 900),
    ("admin-desktop", "http://127.0.0.1:8765/admin", 1440, 1100),
    ("admin-mobile", "http://127.0.0.1:8765/admin", 390, 900),
]

for name, url, w, h in SHOTS:
    path = os.path.join(OUT, f"{name}.png")
    if os.path.exists(path):
        os.remove(path)
    cmd = [
        CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars",
        "--virtual-time-budget=3500",
        f"--window-size={w},{h}",
        f"--screenshot={path}",
        url,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                           creationflags=0x08000000)
        ok = os.path.exists(path) and os.path.getsize(path) > 2000
        size = os.path.getsize(path) if os.path.exists(path) else 0
        print(f"  {'✅' if ok else '❌'} {name:16} {w}x{h}  {size // 1024} KB")
        if not ok and r.stderr:
            print("      ", r.stderr.strip()[:200])
    except Exception as e:
        print(f"  ❌ {name}: {e}")

print()
print("截图目录:", OUT)
for f in sorted(os.listdir(OUT)):
    print("  ", f, os.path.getsize(os.path.join(OUT, f)) // 1024, "KB")
