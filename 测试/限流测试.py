# -*- coding: utf-8 -*-
"""接入限流测试（用完即删）"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 本脚本位于「测试」子目录，项目根（飞传.py / 共享文件夹 / feichuan_data 所在）在上一层
PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = 8905
ADMIN_PW = "RateTest123"
PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'✅' if cond else '❌'} {name}" + (f"  → {detail}" if detail else ""))
    return cond


def wait_port(port, timeout=20):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with socket.create_connection(("127.0.0.1", port), 0.4):
                return True
        except OSError:
            time.sleep(0.3)
    return False


class S:
    """带 Cookie 的会话。注意：管理员 cookie 与普通会话 cookie 分开保存，
    否则登录主站会把 ft_admin 覆盖掉（这正是测试脚本第一版踩到的坑）。"""

    def __init__(self):
        self.cookies = {}      # name -> value

    def _header(self):
        return "; ".join(f"{k}={v}" for k, v in self.cookies.items())

    def req(self, method, path, data=None, timeout=10, host=None):
        url = f"http://127.0.0.1:{PORT}{path}"
        # v2.4：本机（127.0.0.1）来源不再自动免密钥（防公网伪造 Host: 127.0.0.1 白嫖），
        # 从服务日志里取本次访问密钥带上
        try:
            _m = re.search(r"\?key=([0-9a-f]{6,32})",
                           open(os.path.join(PROJ, "_rate.log"), encoding="utf-8",
                                errors="replace").read())
            _k = _m.group(1) if _m else ""
        except OSError:
            _k = ""
        if _k and "key=" not in url:
            url += ("&" if "?" in url else "?") + "key=" + _k
        h = {"Content-Type": "application/json"}
        if self.cookies:
            h["Cookie"] = self._header()
        r = urllib.request.Request(url, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                self._save(resp.headers)
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            self._save(e.headers)
            return e.code, e.read()

    def _save(self, headers):
        for sc in headers.get_all("Set-Cookie") or []:
            kv = sc.split(";")[0]
            if "=" in kv:
                k, v = kv.split("=", 1)
                if v:
                    self.cookies[k.strip()] = v
                else:
                    self.cookies.pop(k.strip(), None)


def js(b):
    try:
        return json.loads(b)
    except Exception:
        return {}


def get_lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("223.5.5.5", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return None


def raw_from(src_ip, dst_ip, port, method, path, body=None, host=None):
    """从指定源 IP 发请求（模拟另一台设备）"""
    sk = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sk.settimeout(8)
    try:
        sk.bind((src_ip, 0))
        sk.connect((dst_ip, port))
    except OSError as e:
        sk.close()
        return 0, str(e).encode()
    h = {"Host": host or f"{dst_ip}:{port}", "Connection": "close",
         "Content-Type": "application/json"}
    if body is not None:
        h["Content-Length"] = str(len(body))
    req = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in h.items()) + "\r\n"
    sk.sendall(req.encode() + (body or b""))
    data = b""
    while True:
        try:
            c = sk.recv(65536)
        except socket.timeout:
            break
        if not c:
            break
        data += c
    sk.close()
    head, _, rest = data.partition(b"\r\n\r\n")
    try:
        st = int(head.split(b"\r\n")[0].decode("latin1").split()[1])
    except Exception:
        st = 0
    return st, rest


share = os.path.join(PROJ, "共享文件夹")
data_dir = os.path.join(PROJ, "feichuan_data")
bak_s, bak_d = share + ".ratebak", data_dir + ".ratebak"
for b in (bak_s, bak_d):
    shutil.rmtree(b, ignore_errors=True)
if os.path.isdir(share):
    shutil.move(share, bak_s)
if os.path.isdir(data_dir):
    shutil.move(data_dir, bak_d)
os.makedirs(share, exist_ok=True)
os.makedirs(data_dir, exist_ok=True)

proc = None
logf = None
try:
    lan = get_lan_ip()
    print("=" * 72)
    print(f" 接入限流测试   局域网IP={lan}")
    print("=" * 72)
    logf = open(os.path.join(PROJ, "_rate.log"), "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [sys.executable, "-u", "飞传.py", "--cli", "--port", str(PORT),
         "--pin", "295471,random", "--admin-pass", ADMIN_PW],
        cwd=PROJ, stdout=logf, stderr=subprocess.STDOUT,
        env=dict(os.environ, PYTHONIOENCODING="utf-8"),   # 日志统一 UTF-8，免踩编码坑（F14）
        creationflags=0x08000000 if os.name == "nt" else 0)
    if not wait_port(PORT):
        print("❌ 未启动")
        sys.exit(1)
    print(" 服务已就绪\n")

    s = S()
    s.req("POST", "/api/admin/login", json.dumps({"password": ADMIN_PW}).encode())

    # ---- 1. 限流状态接口 ----
    print("【1】限流状态接口")
    st, b = s.req("GET", "/api/admin/rate")
    j = js(b)
    check("GET /api/admin/rate → 200", st == 200, f"HTTP {st}")
    check("含 limits 配置", isinstance(j.get("limits"), dict), str(j.get("limits")))
    for k in ("failPerIp", "failLockSec", "authPerIpHour", "authPerHour", "maxDevices"):
        check(f"limits 含 {k}", k in j.get("limits", {}), str(j.get("limits", {}).get(k)))
    check("含在线数", "online" in j, str(j.get("online")))
    check("含锁定列表", isinstance(j.get("lockedIps"), dict), str(j.get("lockedIps")))

    # ---- 2. 回环来源也要计数（v2.4 安全收紧）----
    # 背景：穿透流量经本机 frpc 转发后源 IP 恒为 127.0.0.1。此前把回环放进白名单
    # （"本机不受限"），等于让公网攻击者无限制爆破 4 位连接码。
    # 现在白名单只豁免「接入配额」，**失败锁定对回环来源同样生效**。
    print("\n【2】回环来源（127.0.0.1）也要计数 —— 穿透流量源 IP 就是它")
    codes = []
    for i in range(8):
        st, b = s.req("POST", "/api/login", json.dumps({"pin": "0000"}).encode())
        codes.append(st)
    check("本机连续失败会被锁定（前 5 次 403，第 6 次起 429）",
          codes[:5] == [403] * 5 and codes[5] == 429, str(codes))
    st, b = s.req("POST", "/api/login", json.dumps({"pin": "295471"}).encode())
    check("锁定期间本机正确码也被拒（这正是防爆破的意义）", st == 429, f"HTTP {st}")

    # ---- 3. 单 IP 失败锁定（用局域网 IP 模拟其他设备）----
    print("\n【3】单 IP 失败锁定")
    if not lan or lan.startswith("127."):
        print("  ⚠ 无局域网 IP，跳过")
    else:
        fails = []
        for i in range(8):
            st, b = raw_from(lan, lan, PORT, "POST", "/api/login",
                             body=json.dumps({"pin": "9999"}).encode())
            fails.append(st)
        check("前 5 次失败返回 403", fails[:5] == [403] * 5, str(fails))
        check("第 6 次起被限流 429", 429 in fails[5:], str(fails))
        # 即使密码正确也应被锁
        st, b = raw_from(lan, lan, PORT, "POST", "/api/login",
                         body=json.dumps({"pin": "295471"}).encode())
        check("锁定期间正确码也被拒（429）", st == 429, f"HTTP {st}")

        # 管理后台能看到锁定
        st, b = s.req("GET", "/api/admin/rate")
        locked = js(b).get("lockedIps", {})
        check("管理端可见锁定记录", lan in locked, str(locked))

        # 解除锁定
        st, b = s.req("POST", "/api/admin/rate/reset", b"{}")
        check("解除锁定 → 200", st == 200, f"HTTP {st}")
        st, b = raw_from(lan, lan, PORT, "POST", "/api/login",
                         body=json.dumps({"pin": "295471"}).encode())
        check("解除后正确码可登录", st == 200, f"HTTP {st}")

    # ---- 4. 单 IP 频次限制 ----
    print("\n【4】单 IP 每小时接入频次")
    s.req("POST", "/api/admin/rate/reset", b"{}")
    st, b = s.req("POST", "/api/admin/rate/limits",
                  json.dumps({"limits": {"authPerIpHour": 3, "failPerIp": 0}}).encode())
    check("设置单IP每小时3次 → 200", st == 200, f"HTTP {st}")
    check("阈值已生效", js(b).get("limits", {}).get("authPerIpHour") == 3, str(js(b).get("limits")))
    if lan and not lan.startswith("127."):
        codes = []
        for i in range(6):
            st, b = raw_from(lan, lan, PORT, "POST", "/api/login",
                             body=json.dumps({"pin": "295471"}).encode())
            codes.append(st)
        ok_n = codes.count(200)
        check("成功次数不超过阈值 3", ok_n <= 3, str(codes))
        check("超限后返回 429", 429 in codes, str(codes))

    # ---- 5. 全局频次限制 ----
    print("\n【5】全局每小时接入总次数")
    s.req("POST", "/api/admin/rate/reset", b"{}")
    st, b = s.req("POST", "/api/admin/rate/limits",
                  json.dumps({"limits": {"authPerHour": 2, "authPerIpHour": 0,
                                         "failPerIp": 0, "maxDevices": 0}}).encode())
    check("设置全局每小时2次 → 200", st == 200, f"HTTP {st}")
    if lan and not lan.startswith("127."):
        codes = []
        for i in range(5):
            st, b = raw_from(lan, lan, PORT, "POST", "/api/login",
                             body=json.dumps({"pin": "295471"}).encode())
            codes.append(st)
        check("全局达上限后 429", 429 in codes, str(codes))
    # 本机不受全局限制
    st, b = s.req("POST", "/api/login", json.dumps({"pin": "295471"}).encode())
    check("本机不受全局限制", st == 200, f"HTTP {st}")

    # ---- 6. 同时在线上限 ----
    print("\n【6】同时在线设备上限")
    s.req("POST", "/api/admin/rate/reset", b"{}")
    st, b = s.req("POST", "/api/admin/rate/limits",
                  json.dumps({"limits": {"maxDevices": 1, "authPerHour": 0,
                                         "authPerIpHour": 0, "failPerIp": 0}}).encode())
    check("设置同时在线上限=1 → 200", st == 200, f"HTTP {st}")
    # 制造一个在线设备（本机不计入上限）
    s.req("GET", "/api/session")
    st, b = s.req("GET", "/api/admin/rate")
    check("能读到在线数与上限", js(b).get("limits", {}).get("maxDevices") == 1,
          str(js(b).get("limits", {}).get("maxDevices")))

    # ---- 7. 阈值持久化与恢复 ----
    print("\n【7】阈值管理")
    st, b = s.req("POST", "/api/admin/rate/limits",
                  json.dumps({"limits": {"failPerIp": 10, "authPerIpHour": 0,
                                         "authPerHour": 0, "maxDevices": 0}}).encode())
    check("改失败阈值 → 200", st == 200, f"HTTP {st}")
    st, b = s.req("GET", "/api/admin/rate")
    check("阈值已更新", js(b).get("limits", {}).get("failPerIp") == 10, str(js(b).get("limits")))
    st, b = s.req("POST", "/api/admin/rate/limits",
                  json.dumps({"limits": {"failPerIp": -5}}).encode())
    check("负数阈值被规整为 0", js(b).get("limits", {}).get("failPerIp") == 0, str(js(b).get("limits")))
    st, b = s.req("POST", "/api/admin/rate/limits",
                  json.dumps({"limits": {"unknownKey": 99}}).encode())
    check("未知键被忽略", st == 200, f"HTTP {st}")

    # ---- 8. 限流不影响正常局域网访问（放行态）----
    print("\n【8】限流不误伤正常访问")
    s.req("POST", "/api/admin/rate/limits",
          json.dumps({"limits": {"failPerIp": 5, "authPerIpHour": 100,
                                 "authPerHour": 500, "maxDevices": 50}}).encode())
    s.req("POST", "/api/admin/rate/reset", b"{}")
    st, b = s.req("GET", "/api/list")
    check("本机列表正常", st == 200, f"HTTP {st}")
    if lan and not lan.startswith("127."):
        codes = []
        for i in range(5):
            st, b = raw_from(lan, lan, PORT, "GET", "/api/list")
            codes.append(st)
        check("局域网连续访问全部 200（同一接入只计一次）",
              all(c == 200 for c in codes), str(codes))
        st, b = s.req("GET", "/api/admin/rate")
        n = js(b).get("ipAuthsLastHour", {}).get(lan, 0)
        # 该 IP 在 10 分钟内已活动过 → 这些请求不算"新接入"，故计数为 0 或 1 都合理
        check("同一次访问会话内不重复计数（0 或 1）", n in (0, 1), f"计了 {n} 次")

finally:
    print("\n" + "=" * 72)
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=6)
        except Exception:
            proc.kill()
        print(" 服务已停止")
    if logf:
        logf.close()
    shutil.rmtree(share, ignore_errors=True)
    shutil.rmtree(data_dir, ignore_errors=True)
    if os.path.isdir(bak_s):
        shutil.move(bak_s, share)
    if os.path.isdir(bak_d):
        shutil.move(bak_d, data_dir)
    p = os.path.join(PROJ, "_rate.log")
    if os.path.exists(p):
        os.remove(p)
    print(" 环境已恢复")

print("\n" + "=" * 72)
print(f" 结果：{len(PASS)} 项通过，{len(FAIL)} 项失败")
print("=" * 72)
if FAIL:
    for f in FAIL:
        print("  ✗ " + f)
    sys.exit(1)
print("全部通过 ✅")
