# -*- coding: utf-8 -*-
"""飞传 · 功能回归基线测试
重构前后各跑一次，确保行为完全一致。
用法：python 测试\回归测试.py [--port 8901]（在项目根执行）
"""
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 本脚本位于「测试」子目录，项目根（飞传.py / 共享文件夹 / feichuan_data 所在）在上一层
PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
PORT = 8901
for i, a in enumerate(sys.argv):
    if a == "--port" and i + 1 < len(sys.argv):
        PORT = int(sys.argv[i + 1])

PASS, FAIL, NOTES = [], [], []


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


ACCESS_KEY = ""      # 服务启动后从日志解析（v2.4 起「本机来源」也需凭据，见下）


def req(method, path, data=None, headers=None, timeout=10, base=None):
    """本机请求。

    v2.4 起 127.0.0.1 来源不再自动免密钥 —— 否则公网只要伪造一行
    `Host: 127.0.0.1` 就能白嫖（设计文档 P0-1）。所以这里统一带上本次访问密钥。
    真实用户本机访问请用局域网地址（GUI 窗口显示的就是它），那个仍免密钥。"""
    url = f"http://127.0.0.1:{PORT}{path}" if base is None else base + path
    if ACCESS_KEY and "key=" not in url:
        url += ("&" if "?" in url else "?") + "key=" + ACCESS_KEY
    r = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def get_lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("223.5.5.5", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return None


def raw_http(src_ip, dst_ip, port, method, path, body=None, headers=None, host=None):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(8)
    try:
        s.bind((src_ip, 0))
        s.connect((dst_ip, port))
    except OSError as e:
        s.close()
        return 0, str(e).encode()
    hdrs = dict(headers or {})
    hdrs.setdefault("Host", host or f"{src_ip}:{port}")
    hdrs["Connection"] = "close"
    if body is not None:
        hdrs["Content-Length"] = str(len(body))
    r = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items()) + "\r\n"
    s.sendall(r.encode() + (body or b""))
    data = b""
    while True:
        try:
            c = s.recv(65536)
        except socket.timeout:
            break
        if not c:
            break
        data += c
    s.close()
    head, _, rest = data.partition(b"\r\n\r\n")
    try:
        status = int(head.split(b"\r\n")[0].decode("latin1").split()[1])
    except (IndexError, ValueError):
        status = 0
    return status, rest


# ---------- 准备干净环境 ----------
# 2026-10-17 加固：此前准备阶段在 try 之外、且用 shutil.move + rmtree，
#   · 一旦 move 抛异常（如 feichuan_data/app.lock 被占用）→ 脚本直接退出，
#     已经改名的「共享文件夹」再也不会被恢复（真实事故：用户共享目录一夜消失）；
#   · shutil.move 的目标已存在时会把源目录塞进目标内部（套娃），进一步恶化。
# 现在改为：准备阶段也走 try，且"只改名不删除"、恢复函数可重复调用。
share = os.path.join(PROJ, "共享文件夹")
data_dir = os.path.join(PROJ, "feichuan_data")
bak_share, bak_data = share + ".regbak", data_dir + ".regbak"
_stamp = time.strftime("%H%M%S")


def _set_aside(path, bak):
    """把真实目录改名为 .regbak 留底（不删除；遇到上次残留则再套时间戳，绝不覆盖）"""
    if not os.path.isdir(path):
        return False
    if os.path.isdir(bak):
        stale = bak + "-stale-" + _stamp
        os.rename(bak, stale)
        print(f"  ⚠ 发现上次残留 {os.path.basename(bak)}，已改为 {os.path.basename(stale)}")
    os.rename(path, bak)
    return True


def _restore(bak, path):
    """还原真实目录：目标若已存在就先改名留底，再改名回来（不用 move/rmtree，避免套娃与占用失败）"""
    if not os.path.isdir(bak):
        return False
    if os.path.isdir(path):
        trapped = path + ".test-" + _stamp
        try:
            os.rename(path, trapped)
            print(f"  （测试数据留底：{os.path.basename(trapped)}）")
        except OSError as e:
            print(f"  ⚠ 无法腾出 {os.path.basename(path)}（{e}），恢复中止，请手工处理")
            return False
    try:
        os.rename(bak, path)
        return True
    except OSError as e:
        print(f"  ⚠ 恢复 {os.path.basename(path)} 失败：{e}")
        return False


try:
    _set_aside(share, bak_share)
    _set_aside(data_dir, bak_data)
    os.makedirs(share, exist_ok=True)
    os.makedirs(data_dir, exist_ok=True)
except Exception as _e:
    print(f"  ❌ 准备测试环境失败：{_e}")
    print("  → 立即尝试恢复真实目录…")
    _restore(bak_share, share)
    _restore(bak_data, data_dir)
    sys.exit(1)

proc = None
logf = None
try:
    lan = get_lan_ip()
    print("=" * 72)
    print(f" 飞传功能回归基线   端口={PORT}  局域网IP={lan}")
    print("=" * 72)

    logf = open(os.path.join(PROJ, "_reg.log"), "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [PY, "-u", "飞传.py", "--cli", "--port", str(PORT),
         "--pin", "295471,random", "--pin-ttl", "10", "--host", "test.example.com"],
        cwd=PROJ, stdout=logf, stderr=subprocess.STDOUT,
        # PYTHONIOENCODING 必写：否则子进程 stdout 按系统默认 GBK 写日志，
        # 本脚本却按 UTF-8 读 → 中文全乱码，连"随机码登录"用的正则都匹配不上（踩坑 F14）
        env=dict(os.environ, PYTHONIOENCODING="utf-8"),
        creationflags=0x08000000 if os.name == "nt" else 0)
    if not wait_port(PORT):
        print("❌ 服务未启动")
        logf.close()
        print(open(os.path.join(PROJ, "_reg.log"), encoding="utf-8", errors="replace").read()[-3000:])
        sys.exit(1)
    time.sleep(0.5)
    logf.flush()
    try:
        _lt = open(os.path.join(PROJ, "_reg.log"), encoding="utf-8", errors="replace").read()
        _m = re.search(r"\?key=([0-9a-f]{6,32})", _lt)
        ACCESS_KEY = _m.group(1) if _m else ""
    except OSError:
        ACCESS_KEY = ""
    print(f" 服务已就绪（本机访问密钥 {ACCESS_KEY[:4]}…）\n")

    # ===== 1. 基础接口 =====
    print("【1】基础接口")
    st, b, _ = req("GET", "/api/ping")
    check("GET /api/ping → 200", st == 200, f"HTTP {st}")
    st, b, _ = req("GET", "/")
    check("GET / → 200 HTML", st == 200 and b"<html" in b.lower(), f"{len(b)} 字节")
    st, b, _ = req("GET", "/manifest.webmanifest")
    check("GET /manifest.webmanifest → 200", st == 200, f"HTTP {st}")
    st, b, _ = req("GET", "/icon.png")
    check("GET /icon.png → 200 PNG", st == 200 and b[:4] == b"\x89PNG", f"HTTP {st}")
    st, b, _ = req("GET", "/icon512.png")
    check("GET /icon512.png → 200", st == 200 and b[:4] == b"\x89PNG", f"HTTP {st}")
    st, b, _ = req("GET", "/favicon.ico")
    check("GET /favicon.ico → 200", st == 200, f"HTTP {st}")
    st, b, _ = req("GET", "/sw.js")
    check("GET /sw.js → 200 且含缓存版本", st == 200 and b"ft-static-v" in b, f"HTTP {st}")
    st, b, _ = req("GET", "/api/nonexistent")
    check("GET 未知 API → 404", st == 404, f"HTTP {st}")

    # ===== 2. session 字段 =====
    print("\n【2】/api/session 字段")
    st, b, _ = req("GET", "/api/session")
    j = json.loads(b)
    check("auth=True（带凭据的本机来源）", j.get("auth") is True)
    # v2.4 起「本机（127.0.0.1）来源」不再自动算局域网 —— 否则公网伪造一行
    # `Host: 127.0.0.1` 就能免密钥白嫖。所以这三条语义改用**真实局域网来源 IP** 验证
    # （另见【13】节的公网视角用例）。
    _lan2 = get_lan_ip()
    if _lan2:
        _stl, _bl = raw_http(_lan2, _lan2, PORT, "GET", "/api/session")
        _jl = json.loads(_bl)
        check("lanFree=True（局域网来源）", _jl.get("lanFree") is True, str(_jl.get("lanFree")))
        check("局域网来源拿到 key", len(_jl.get("key") or "") == 12, f"len={len(_jl.get('key') or '')}")
        check("局域网来源有 shareUrl", bool(_jl.get("shareUrl")))
        check("本机来源不下发 key（防伪造 Host 白嫖）", (j.get("key") or "") == "", f"key={j.get('key')!r}")
    else:
        NOTES.append("跳过局域网 session 字段测试（未取到局域网 IP）")
    check("有 name/freeGB", "name" in j and "freeGB" in j)
    check("有 urls/here/hosts", all(k in j for k in ("urls", "here", "hosts")))
    check("pinOn=True", j.get("pinOn") is True)
    check("pinCount=2", j.get("pinCount") == 2, str(j.get("pinCount")))
    check("pinLen=4（最短）", j.get("pinLen") == 4, str(j.get("pinLen")))
    check("pinMax=6（最长）", j.get("pinMax") == 6, str(j.get("pinMax")))
    check("pinTtl 存在且 ≤600", isinstance(j.get("pinTtl"), int) and 0 < j["pinTtl"] <= 600, str(j.get("pinTtl")))
    check("pinTtlMax=600", j.get("pinTtlMax") == 600, str(j.get("pinTtlMax")))
    # v2.4：本机来源不再获得 key（见上方说明），这条改为断言"不泄露"
    check("本机不下发 key", (j.get("key") or "") == "", f"key={j.get('key')!r}")

    # ===== 3. 上传/下载 =====
    print("\n【3】上传与下载")
    data = bytes(range(256)) * 8      # 2048 字节
    st, b, _ = req("PUT", "/api/upload/reg.bin", data=data,
                   headers={"Content-Type": "application/octet-stream"})
    check("PUT 上传 → 200", st == 200, f"HTTP {st}")
    st, b, _ = req("GET", "/api/download/reg.bin?dl=1")
    check("GET 下载内容一致", st == 200 and b == data, f"{len(b)} 字节")

    st, b, _ = req("GET", "/api/upload/probe/reg.bin")
    pj = json.loads(b)
    check("probe 探测已存在文件", pj.get("exists") is True and pj.get("size") == 2048, str(pj))
    st, b, _ = req("GET", "/api/upload/probe/nope.bin")
    pj2 = json.loads(b)
    check("probe 探测不存在文件", pj2.get("exists") is False, str(pj2))

    # ===== 4. Range =====
    print("\n【4】Range 支持")
    st, b, h = req("GET", "/api/download/reg.bin?dl=1", headers={"Range": "bytes=-100"})
    check("后缀 bytes=-100 → 206 末100字节", st == 206 and b == data[-100:], f"HTTP {st}")
    st, b, h = req("GET", "/api/download/reg.bin?dl=1", headers={"Range": "bytes=0-99"})
    check("前缀 bytes=0-99 → 206", st == 206 and len(b) == 100, f"HTTP {st}")
    st, b, h = req("GET", "/api/download/reg.bin?dl=1", headers={"Range": "bytes=2000-"})
    check("开放 bytes=2000- → 48 字节", st == 206 and len(b) == 48, f"HTTP {st}")
    st, b, h = req("GET", "/api/download/reg.bin?dl=1", headers={"Range": "bytes=99999-"})
    check("越界 → 416", st == 416, f"HTTP {st}")
    st, b, h = req("GET", "/api/download/reg.bin?dl=1", headers={"Range": "bytes=0-0,5-9"})
    check("多段 → 200 全量", st == 200 and len(b) == 2048, f"HTTP {st}")

    # ===== 5. 文件列表 / 删除 / zip =====
    print("\n【5】列表 / 删除 / zip")
    req("PUT", "/api/upload/docs/%E5%AD%90/inner.txt", data=b"deep-content",
        headers={"Content-Type": "application/octet-stream"})
    st, b, _ = req("GET", "/api/list")
    files = json.loads(b).get("files", [])
    names = [f["name"] for f in files]
    check("列表含根文件", "reg.bin" in names, str(names))
    check("列表含子目录文件", any("inner.txt" in n for n in names), str(names))
    check("文件项含 size/mtime", all("size" in f and "mtime" in f for f in files))

    st, b, _ = req("GET", "/api/zip")
    check("zip 打包 → 200", st == 200, f"HTTP {st}")
    if st == 200:
        z = zipfile.ZipFile(io.BytesIO(b))
        znames = z.namelist()
        check("zip 含根文件", "reg.bin" in znames, str(znames))
        check("zip 含子目录文件", any("inner.txt" in n for n in znames), str(znames))
        check("zip 中 reg.bin 内容一致", z.read("reg.bin") == data)

    st, b, _ = req("PUT", "/api/upload/todelete.txt", data=b"x",
                   headers={"Content-Type": "application/octet-stream"})
    st, b, _ = req("DELETE", "/api/file/todelete.txt")
    check("DELETE 文件 → 200", st == 200, f"HTTP {st}")
    check("文件确实被删", not os.path.exists(os.path.join(share, "todelete.txt")))

    # ===== 6. 并发同名上传 =====
    print("\n【6】并发同名上传（原子去重）")
    results = []

    def up(tag):
        st, b, _ = req("PUT", "/api/upload/same.txt", data=tag.encode() * 50,
                       headers={"Content-Type": "application/octet-stream"})
        try:
            results.append((st, json.loads(b).get("name")))
        except Exception:
            results.append((st, None))

    ts = [threading.Thread(target=up, args=(f"T{i}",)) for i in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    oknames = [n for s, n in results if s == 200]
    check("4 并发全部 200", len(oknames) == 4, str(results))
    check("4 并发得到 4 个不同名", len(set(oknames)) == 4, str(oknames))

    # ===== 7. 消息 =====
    print("\n【7】消息")
    st, b, _ = req("POST", "/api/messages", data=json.dumps({"text": "回归测试消息"}).encode(),
                   headers={"Content-Type": "application/json"})
    check("POST 发消息 → 200", st == 200, f"HTTP {st}")
    st, b, _ = req("GET", "/api/messages?after=0")
    msgs = json.loads(b).get("msgs", [])
    check("能拉到消息", any(m.get("text") == "回归测试消息" for m in msgs), f"{len(msgs)} 条")
    check("消息含 id/ip/plat/ts/self", all(k in msgs[-1] for k in ("id", "ip", "plat", "ts", "self")) if msgs else False)
    st, b, _ = req("GET", "/api/messages?after=999999")
    check("after 很大 → 空列表", json.loads(b).get("msgs") == [], "")

    # ===== 8. 设备 =====
    print("\n【8】设备")
    st, b, _ = req("GET", "/api/devices")
    devs = json.loads(b).get("devices", [])
    check("设备列表可用", isinstance(devs, list) and len(devs) >= 1, f"{len(devs)} 个")
    check("设备含 ip/plat/name/last", all(k in devs[0] for k in ("ip", "plat", "name", "last")) if devs else False)
    st, b, _ = req("POST", "/api/devices/name",
                   data=json.dumps({"ip": "127.0.0.1", "name": "回归设备"}).encode(),
                   headers={"Content-Type": "application/json"})
    check("重命名设备 → 200", st == 200, f"HTTP {st}")
    st, b, _ = req("GET", "/api/devices")
    devs2 = json.loads(b).get("devices", [])
    check("重命名已生效", any(d.get("name") == "回归设备" for d in devs2), str([d.get("name") for d in devs2]))

    # ===== 9. 设置 =====
    print("\n【9】设置")
    st, b, _ = req("GET", "/api/settings")
    sj = json.loads(b).get("settings", {})
    check("GET settings 可用", "autocleanDays" in sj, str(sj))
    st, b, _ = req("POST", "/api/settings",
                   data=json.dumps({"autocleanDays": 7}).encode(),
                   headers={"Content-Type": "application/json"})
    check("设置自动清理 → 200", st == 200, f"HTTP {st}")
    st, b, _ = req("GET", "/api/settings")
    check("设置已保存", json.loads(b)["settings"].get("autocleanDays") == 7, "")
    st, b, _ = req("POST", "/api/settings",
                   data=json.dumps({"allowedHost": "bad host!"}).encode(),
                   headers={"Content-Type": "application/json"})
    check("非法域名被拒 → 400", st == 400, f"HTTP {st}")

    # ===== 10. 历史 =====
    print("\n【10】历史记录")
    st, b, _ = req("GET", "/api/history")
    hj = json.loads(b)
    check("GET history 有 transfers", isinstance(hj.get("transfers"), list), f"{len(hj.get('transfers',[]))} 条")

    # ===== 11. 登录 / 连接码 =====
    print("\n【11】登录与连接码")
    st, b, _ = req("POST", "/api/login", data=json.dumps({"pin": "295471"}).encode(),
                   headers={"Content-Type": "application/json"})
    check("自定义码登录 → 200", st == 200, f"HTTP {st}")
    st, b, _ = req("POST", "/api/login", data=json.dumps({"pin": "0000"}).encode(),
                   headers={"Content-Type": "application/json"})
    check("错误码 → 403", st == 403, f"HTTP {st}")
    st, b, _ = req("POST", "/api/login", data=json.dumps({"pin": "abc"}).encode(),
                   headers={"Content-Type": "application/json"})
    check("非数字码 → 403", st == 403, f"HTTP {st}")

    # 随机码从控制台日志里读（因为每次随机）
    log_txt = open(os.path.join(PROJ, "_reg.log"), encoding="utf-8", errors="replace").read()
    codes = re.findall(r"➜ (\d{4})\s+\[随机", log_txt)
    if codes:
        st, b, _ = req("POST", "/api/login", data=json.dumps({"pin": codes[0]}).encode(),
                       headers={"Content-Type": "application/json"})
        check("随机码登录 → 200", st == 200, f"码={codes[0]} HTTP {st}")
    else:
        check("随机码登录 → 200", False, "未能从日志解析出随机码")

    # ===== 12. 安全：路径穿越 =====
    print("\n【12】安全：路径穿越")
    for bad in ["../../../windows/win.ini", "..%2f..%2fsecret", "a/../../b.txt"]:
        st, b, _ = req("GET", f"/api/download/{bad}")
        check(f"拒绝穿越 {bad}", st in (400, 404), f"HTTP {st}")

    # ===== 13. 安全：公网视角 =====
    print("\n【13】安全：公网来源判定（伪造 Host）")
    if lan and not lan.startswith("127."):
        st, b = raw_http(lan, lan, PORT, "GET", "/api/session", host="test.example.com")
        if st:
            sj2 = json.loads(b)
            check("穿透域名 Host → lanFree=False", sj2.get("lanFree") is False, str(sj2.get("lanFree")))
            check("穿透域名 Host → 不下发 key", not sj2.get("key"), f"key={sj2.get('key')!r}")
            check("穿透域名 Host → auth=False", sj2.get("auth") is False, str(sj2.get("auth")))
        st, b = raw_http(lan, lan, PORT, "GET", "/api/list", host="test.example.com")
        check("穿透域名调 API → 401", st == 401, f"HTTP {st}")

        st, b = raw_http(lan, lan, PORT, "GET", "/api/session")
        sj3 = json.loads(b)
        check("局域网来源 → lanFree=True", sj3.get("lanFree") is True, str(sj3.get("lanFree")))
        check("局域网来源 → 有 key", bool(sj3.get("key")))
        st, b = raw_http(lan, lan, PORT, "GET", "/api/list")
        check("局域网来源免密钥可列文件", st == 200, f"HTTP {st}")

        st, b = raw_http(lan, lan, PORT, "GET", "/api/list", host="evil.not-registered.com")
        check("未登记域名 → 403", st == 403, f"HTTP {st}")
    else:
        NOTES.append("跳过公网视角测试（未取到局域网 IP）")

    # ===== 14. 安全：请求体 =====
    print("\n【14】安全：请求体限制")
    import http.client
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=8)
    c.putrequest("POST", "/api/login")
    c.putheader("Content-Length", str(50 * 1024 * 1024))
    c.putheader("Host", "127.0.0.1")
    c.endheaders()
    try:
        r = c.getresponse()
        check("超大 POST → 413", r.status == 413, f"HTTP {r.status}")
        r.read()
    except http.client.RemoteDisconnected:
        check("超大 POST → 断开", True, "RemoteDisconnected")
    except Exception as e:
        check("超大 POST 处理", False, f"{type(e).__name__}")
    c.close()

    # 非法 Content-Length
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=8)
    c.putrequest("PUT", f"/api/upload/x.txt?key={ACCESS_KEY}")
    c.putheader("Content-Length", "abc")
    c.putheader("Host", "127.0.0.1")
    c.endheaders()
    c.send(b"GARBAGE")
    try:
        r = c.getresponse()
        check("非法 Content-Length → 400", r.status == 400, f"HTTP {r.status}")
        r.read()
    except http.client.RemoteDisconnected:
        check("非法 Content-Length → 断开（防走私）", True, "RemoteDisconnected")
    except Exception as e:
        check("非法 Content-Length 处理", False, f"{type(e).__name__}")
    c.close()

    # ===== 15. 续传 =====
    print("\n【15】断点续传")
    st, b, _ = req("PUT", "/api/upload/resume.bin", data=b"0123456789",
                   headers={"Content-Type": "application/octet-stream"})
    check("首次上传 10 字节", st == 200, f"HTTP {st}")
    st, b, _ = req("PUT", "/api/upload/resume.bin", data=b"ABCDE",
                   headers={"Content-Type": "application/octet-stream", "Upload-Offset": "10"})
    check("续传 5 字节 → 200", st == 200, f"HTTP {st}")
    st, b, _ = req("GET", "/api/download/resume.bin?dl=1")
    check("续传后内容 = 0123456789ABCDE", b == b"0123456789ABCDE", str(b))
    st, b, _ = req("PUT", "/api/upload/resume.bin", data=b"X",
                   headers={"Content-Type": "application/octet-stream", "Upload-Offset": "3"})
    check("偏移不匹配 → 409", st == 409, f"HTTP {st}")

    # ===== 16. 隐藏文件 =====
    print("\n【16】隐藏文件名")
    st, b, _ = req("PUT", "/api/upload/.hiddenfile", data=b"dot",
                   headers={"Content-Type": "application/octet-stream"})
    check("可上传 .hiddenfile", st == 200, f"HTTP {st}")
    on_disk = [f for f in os.listdir(share) if f.startswith(".hidden")]
    check("磁盘保留前导点", on_disk == [".hiddenfile"], str(on_disk))

    # ===== 17. frp 状态 =====
    print("\n【17】frp 状态接口")
    st, b, _ = req("GET", "/api/frp")
    fj = json.loads(b)
    check("GET /api/frp 可用", all(k in fj for k in ("installed", "running", "version", "log")), str(list(fj.keys())))
    check("installed=True", fj.get("installed") is True, str(fj.get("installed")))
    check("running=False（未启动）", fj.get("running") is False, str(fj.get("running")))
    check("version=0.71.0", fj.get("version") == "0.71.0", str(fj.get("version")))
    st, b, _ = req("POST", "/api/frp/stop", data=b"{}",
                   headers={"Content-Type": "application/json"})
    check("POST /api/frp/stop → 200", st == 200, f"HTTP {st}")

    # ===== 18. 错误处理 =====
    print("\n【18】错误处理")
    st, b, _ = req("POST", "/api/messages", data=b"{bad json",
                   headers={"Content-Type": "application/json"})
    check("非法 JSON → 400", st == 400, f"HTTP {st}")
    st, b, _ = req("POST", "/api/messages", data=json.dumps({"text": "x", "to": "not-an-ip"}).encode(),
                   headers={"Content-Type": "application/json"})
    check("非法目标设备 → 400", st == 400, f"HTTP {st}")
    st, b, _ = req("DELETE", "/api/file/nonexistent.txt")
    check("删不存在文件 → 404", st == 404, f"HTTP {st}")
    st, b, _ = req("GET", "/api/download/nonexistent.txt")
    check("下载不存在文件 → 404", st == 404, f"HTTP {st}")

    # ===== 19. 持久化 =====
    print("\n【19】数据持久化")
    hj = json.load(open(os.path.join(data_dir, "history.json"), encoding="utf-8"))
    check("history.json 有 messages", isinstance(hj.get("messages"), list) and len(hj["messages"]) > 0,
          f"{len(hj.get('messages',[]))} 条")
    check("history.json 有 transfers", len(hj.get("transfers", [])) > 0, f"{len(hj.get('transfers',[]))} 条")
    sj = json.load(open(os.path.join(data_dir, "settings.json"), encoding="utf-8"))
    check("settings.json 保存了 autocleanDays", sj.get("autocleanDays") == 7, str(sj))

finally:
    print("\n" + "=" * 72)
    print(" 清理与恢复")
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=6)
        except Exception:
            proc.kill()
        print("  服务已停止")
    if logf:
        logf.close()
    # 恢复原始目录（用 _restore：改名而非 move/rmtree，可重复调用、不会套娃）
    if _restore(bak_share, share):
        print("  共享文件夹已恢复")
    else:
        print("  ⚠ 共享文件夹未恢复（.regbak 可能不存在，或目标被占用）")
    if _restore(bak_data, data_dir):
        print("  feichuan_data 已恢复")
    else:
        print("  ⚠ feichuan_data 未恢复（.regbak 可能不存在，或目标被占用）")
    p = os.path.join(PROJ, "_reg.log")
    if os.path.exists(p):
        os.remove(p)

print("\n" + "=" * 72)
print(f" 回归结果：{len(PASS)} 项通过，{len(FAIL)} 项失败")
if NOTES:
    for n in NOTES:
        print(f"  注：{n}")
print("=" * 72)
if FAIL:
    print("失败项：")
    for f in FAIL:
        print("  ✗ " + f)
    sys.exit(1)
print("全部通过 ✅")
