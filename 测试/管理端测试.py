# -*- coding: utf-8 -*-
"""管理员后端测试（用完即删）"""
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
PORT = 8904
ADMIN_PW = "TestAdmin123"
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


class Session:
    """带 Cookie 的简单 HTTP 会话"""

    def __init__(self):
        self.cookie = ""

    def req(self, method, path, data=None, timeout=10):
        url = f"http://127.0.0.1:{PORT}{path}"
        # v2.4：本机（127.0.0.1）来源不再自动免密钥（否则公网伪造一行 Host: 127.0.0.1 就能白嫖），
        # 从服务日志里取本次访问密钥带上
        try:
            _m = re.search(r"\?key=([0-9a-f]{6,32})",
                           open(os.path.join(PROJ, "_adm_test.log"), encoding="utf-8",
                                errors="replace").read())
            _k = _m.group(1) if _m else ""
        except OSError:
            _k = ""
        if _k and "key=" not in url:
            url += ("&" if "?" in url else "?") + "key=" + _k
        h = {"Content-Type": "application/json"}
        if self.cookie:
            h["Cookie"] = self.cookie
        r = urllib.request.Request(url, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                setc = resp.headers.get("Set-Cookie")
                if setc:
                    self.cookie = setc.split(";")[0]
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            setc = e.headers.get("Set-Cookie")
            if setc:
                self.cookie = setc.split(";")[0]
            return e.code, e.read()


def js(b):
    try:
        return json.loads(b)
    except Exception:
        return {}


share = os.path.join(PROJ, "共享文件夹")
data_dir = os.path.join(PROJ, "feichuan_data")
bak_share, bak_data = share + ".admbak", data_dir + ".admbak"
for b in (bak_share, bak_data):
    shutil.rmtree(b, ignore_errors=True)
if os.path.isdir(share):
    shutil.move(share, bak_share)
if os.path.isdir(data_dir):
    shutil.move(data_dir, bak_data)
os.makedirs(share, exist_ok=True)
os.makedirs(data_dir, exist_ok=True)
# 预置一批测试文件
for n in ["a.txt", "b.txt", "docs/c.txt", "docs/sub/d.bin"]:
    fp = os.path.join(share, *n.split("/"))
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    open(fp, "wb").write(b"x" * 100)

proc = None
logf = None
try:
    print("=" * 72)
    print(" 管理员后端测试")
    print("=" * 72)
    logf = open(os.path.join(PROJ, "_adm_test.log"), "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [sys.executable, "-u", "飞传.py", "--cli", "--port", str(PORT),
         "--pin", "295471,random", "--pin-ttl", "10", "--admin-pass", ADMIN_PW],
        cwd=PROJ, stdout=logf, stderr=subprocess.STDOUT,
        env=dict(os.environ, PYTHONIOENCODING="utf-8"),   # 日志统一 UTF-8，免踩编码坑（F14）
        creationflags=0x08000000 if os.name == "nt" else 0)
    if not wait_port(PORT):
        print("❌ 服务未启动")
        sys.exit(1)
    print(" 服务已就绪\n")

    s = Session()

    # ---- 1. 访问控制 ----
    print("【1】访问控制")
    st, b = s.req("GET", "/api/admin/ping")
    check("未登录 ping → 401", st == 401, f"HTTP {st}")
    st, b = s.req("GET", "/api/admin/overview")
    check("未登录访问 overview → 401", st == 401, f"HTTP {st}")
    check("401 带 needAdmin 标记", js(b).get("needAdmin") is True, str(js(b)))
    st, b = s.req("GET", "/admin")
    check("未登录可打开 /admin 页面（前端再登录）", st == 200, f"HTTP {st}")
    check("/admin 页面含管理界面", "飞传".encode("utf-8") in b and "管理后台".encode("utf-8") in b)

    # ---- 2. 登录 ----
    print("\n【2】管理员登录")
    st, b = s.req("POST", "/api/admin/login", json.dumps({"password": "wrong"}).encode())
    check("错误密码 → 403", st == 403, f"HTTP {st}")
    check("错误提示不含敏感信息", "不对" in js(b).get("err", ""), js(b).get("err"))
    st, b = s.req("POST", "/api/admin/login", json.dumps({"password": ADMIN_PW}).encode())
    check("正确密码 → 200", st == 200, f"HTTP {st}")
    check("登录后有会话 Cookie", bool(s.cookie), s.cookie[:24])
    st, b = s.req("GET", "/api/admin/ping")
    check("登录后 ping → 200", st == 200, f"HTTP {st}")

    # ---- 3. 总览 ----
    print("\n【3】仪表盘总览")
    st, b = s.req("GET", "/api/admin/overview")
    j = js(b)
    check("overview → 200", st == 200, f"HTTP {st}")
    for k in ("name", "port", "uptime", "fileCount", "fileBytes", "freeGB",
              "deviceCount", "msgCount", "histCount", "hosts", "frp", "adminUser"):
        check(f"含字段 {k}", k in j)
    check("fileCount=4（预置文件）", j.get("fileCount") == 4, str(j.get("fileCount")))
    check("fileBytes=400", j.get("fileBytes") == 400, str(j.get("fileBytes")))
    check("adminUser=admin", j.get("adminUser") == "admin", str(j.get("adminUser")))

    # ---- 4. 文件管理 ----
    print("\n【4】文件管理")
    st, b = s.req("GET", "/api/admin/files")
    fj = js(b)
    names = [f["name"] for f in fj.get("files", [])]
    check("列出全部 4 个文件", len(names) == 4, str(names))
    check("含子目录文件", "docs/sub/d.bin" in names, str(names))
    check("返回总大小", fj.get("total") == 400, str(fj.get("total")))

    st, b = s.req("POST", "/api/admin/files/rename",
                  json.dumps({"from": "a.txt", "to": "renamed.txt"}).encode())
    check("重命名 → 200", st == 200, f"HTTP {st}")
    check("磁盘上确实改名", os.path.isfile(os.path.join(share, "renamed.txt")))
    st, b = s.req("POST", "/api/admin/files/rename",
                  json.dumps({"from": "renamed.txt", "to": "b.txt"}).encode())
    check("重命名到已存在名 → 409", st == 409, f"HTTP {st}")
    st, b = s.req("POST", "/api/admin/files/rename",
                  json.dumps({"from": "../../evil", "to": "x.txt"}).encode())
    check("重命名穿越路径 → 400", st == 400, f"HTTP {st}")

    st, b = s.req("POST", "/api/admin/files/remove", json.dumps({"name": "b.txt"}).encode())
    check("删除文件 → 200", st == 200, f"HTTP {st}")
    check("文件确实被删", not os.path.exists(os.path.join(share, "b.txt")))
    st, b = s.req("POST", "/api/admin/files/remove", json.dumps({"name": "../x"}).encode())
    check("删除穿越路径 → 400", st == 400, f"HTTP {st}")

    # ---- 5. 消息与日志 ----
    print("\n【5】消息与日志")
    st, b = s.req("POST", "/api/admin/broadcast", json.dumps({"text": "系统播报测试"}).encode())
    check("系统播报 → 200", st == 200, f"HTTP {st}")
    st, b = s.req("GET", "/api/admin/messages")
    msgs = js(b).get("msgs", [])
    check("能看到播报消息", any(m.get("text") == "系统播报测试" for m in msgs), f"{len(msgs)} 条")
    check("播报是 sys 消息", any(m.get("sys") for m in msgs if m.get("text") == "系统播报测试"))

    st, b = s.req("GET", "/api/admin/logs")
    check("能看传输动态", isinstance(js(b).get("logs"), list), f"{len(js(b).get('logs',[]))} 条")

    st, b = s.req("POST", "/api/admin/messages/clear", b"{}")
    check("清空消息 → 200", st == 200, f"HTTP {st}")
    st, b = s.req("GET", "/api/admin/messages")
    check("消息已清空", len(js(b).get("msgs", [])) == 0, "")

    st, b = s.req("POST", "/api/admin/logs/clear", b"{}")
    check("清空动态 → 200", st == 200, f"HTTP {st}")
    st, b = s.req("GET", "/api/admin/logs")
    check("动态已清空", len(js(b).get("logs", [])) == 0, "")

    # ---- 6. 连接码管理 ----
    print("\n【6】连接码管理")
    st, b = s.req("GET", "/api/admin/pins")
    pj = js(b)
    check("列出连接码", len(pj.get("list", [])) == 2, str([p["code"] for p in pj.get("list", [])]))
    check("区分自定义/随机", any(p["custom"] for p in pj["list"]) and any(not p["custom"] for p in pj["list"]),
          str([(p["code"], p["custom"]) for p in pj["list"]]))

    st, b = s.req("POST", "/api/admin/pins/add", json.dumps({"code": "8888"}).encode())
    check("添加自定义码 → 200", st == 200, f"HTTP {st}")
    st, b = s.req("GET", "/api/admin/pins")
    check("新码已加入", any(p["code"] == "8888" and p["custom"] for p in js(b).get("list", [])), "")
    st2, b2 = s.req("POST", "/api/admin/pins/add", json.dumps({"code": "8888"}).encode())
    check("重复添加 → 409", st2 == 409, f"HTTP {st2}")
    st, b = s.req("POST", "/api/admin/pins/add", json.dumps({"code": "ab"}).encode())
    check("非数字码 → 400", st == 400, f"HTTP {st}")

    # 验证新码真能登录
    s2 = Session()
    st, b = s2.req("POST", "/api/login", json.dumps({"pin": "8888"}).encode())
    check("新增的码可登录主站", st == 200, f"HTTP {st}")

    st, b = s.req("POST", "/api/admin/pins/remove", json.dumps({"code": "8888"}).encode())
    check("删除连接码 → 200", st == 200, f"HTTP {st}")
    s3 = Session()
    st, b = s3.req("POST", "/api/login", json.dumps({"pin": "8888"}).encode())
    check("删除后该码失效", st == 403, f"HTTP {st}")

    st, b = s.req("POST", "/api/admin/pins/roll", b"{}")
    check("换随机码 → 200", st == 200, f"HTTP {st}")

    st, b = s.req("POST", "/api/admin/pins/ttl", json.dumps({"ttl": 1800}).encode())
    check("设置 TTL=1800 → 200", st == 200, f"HTTP {st}")
    st, b = s.req("GET", "/api/admin/pins")
    check("TTL 已生效", js(b).get("ttlMax") == 1800, str(js(b).get("ttlMax")))
    st, b = s.req("POST", "/api/admin/pins/ttl", json.dumps({"ttl": 5}).encode())
    check("TTL 过小 → 400", st == 400, f"HTTP {st}")
    st, b = s.req("POST", "/api/admin/pins/ttl", json.dumps({"ttl": 0}).encode())
    check("TTL=0（永不过期）→ 200", st == 200, f"HTTP {st}")

    # ---- 7. 设置 ----
    print("\n【7】设置")
    st, b = s.req("POST", "/api/admin/settings", json.dumps({"autocleanDays": 7}).encode())
    check("设置自动清理 → 200", st == 200, f"HTTP {st}")
    st, b = s.req("GET", "/api/admin/overview")
    check("设置已生效", js(b).get("autocleanDays") == 7, str(js(b).get("autocleanDays")))
    st, b = s.req("POST", "/api/admin/settings", json.dumps({"allowedHost": "frp.test.com"}).encode())
    check("添加信任域名 → 200", st == 200, f"HTTP {st}")
    check("返回域名列表", "frp.test.com" in js(b).get("hosts", []), str(js(b).get("hosts")))
    st, b = s.req("POST", "/api/admin/settings", json.dumps({"allowedHost": "bad host!"}).encode())
    check("非法域名 → 400", st == 400, f"HTTP {st}")

    # ---- 8. 设备与会话 ----
    print("\n【8】设备与会话")
    st, b = s.req("GET", "/api/admin/devices")
    check("设备列表可用", isinstance(js(b).get("devices"), list), f"{len(js(b).get('devices',[]))} 台")
    # 先制造一个普通设备会话（用 GET 触发设备记录）
    s4 = Session()
    s4.req("GET", "/api/session")
    st, b = s.req("POST", "/api/admin/kick", b"{}")
    check("踢出会话 → 200", st == 200, f"HTTP {st}")
    check("返回踢出数量", isinstance(js(b).get("kicked"), int), str(js(b).get("kicked")))

    st, b = s.req("POST", "/api/admin/ban", json.dumps({"ip": "10.9.9.9"}).encode())
    check("封禁 IP → 200", st == 200, f"HTTP {st}")
    st, b = s.req("GET", "/api/admin/overview")
    check("封禁列表已更新", "10.9.9.9" in js(b).get("banned", []), str(js(b).get("banned")))
    st, b = s.req("POST", "/api/admin/unban", json.dumps({"ip": "10.9.9.9"}).encode())
    check("解封 → 200", st == 200, f"HTTP {st}")

    # 封禁逻辑验证：本机应受保护（防止管理员把自己锁死）
    st, b = s.req("POST", "/api/admin/ban", json.dumps({"ip": "127.0.0.1"}).encode())
    check("封禁本机 → 200（记录）", st == 200, f"HTTP {st}")
    st, b = s.req("GET", "/api/session")
    check("本机永不被封禁（防自锁）", st == 200, f"HTTP {st}")
    st, b = s.req("GET", "/api/admin/overview")
    check("本机仍可管理（防自锁）", st == 200, f"HTTP {st}")
    st, b = s.req("POST", "/api/admin/unban", json.dumps({"ip": "127.0.0.1"}).encode())
    check("解封本机 → 200", st == 200, f"HTTP {st}")

    # ---- 9. 清空共享目录 ----
    print("\n【9】清空共享目录")
    st, b = s.req("POST", "/api/admin/files/clear", b"{}")
    check("清空 → 200", st == 200, f"HTTP {st}")
    check("返回清理数量", js(b).get("removed") == 3, str(js(b).get("removed")))
    st, b = s.req("GET", "/api/admin/files")
    check("确实清空了", len(js(b).get("files", [])) == 0, "")
    check("共享目录本身仍存在", os.path.isdir(share))

    # ---- 10. 密码管理 ----
    print("\n【10】密码管理")
    st, b = s.req("POST", "/api/admin/password",
                  json.dumps({"old": "wrong", "new": "newpass123"}).encode())
    check("旧密码错 → 403", st == 403, f"HTTP {st}")
    st, b = s.req("POST", "/api/admin/password",
                  json.dumps({"old": ADMIN_PW, "new": "123"}).encode())
    check("新密码过短 → 400", st == 400, f"HTTP {st}")
    st, b = s.req("POST", "/api/admin/password",
                  json.dumps({"old": ADMIN_PW, "new": "NewPass456"}).encode())
    check("改密码 → 200", st == 200, f"HTTP {st}")
    st, b = s.req("GET", "/api/admin/overview")
    check("改密码后旧会话失效 → 401", st == 401, f"HTTP {st}")

    s5 = Session()
    st, b = s5.req("POST", "/api/admin/login", json.dumps({"password": ADMIN_PW}).encode())
    check("旧密码不可用 → 403", st == 403, f"HTTP {st}")
    st, b = s5.req("POST", "/api/admin/login", json.dumps({"password": "NewPass456"}).encode())
    check("新密码可登录 → 200", st == 200, f"HTTP {st}")

    # ---- 11. 持久化与安全 ----
    print("\n【11】持久化与安全")
    admin_file = os.path.join(data_dir, "admin.json")
    check("admin.json 已生成", os.path.isfile(admin_file))
    if os.path.isfile(admin_file):
        content = open(admin_file, encoding="utf-8").read()
        check("不存明文密码", "NewPass456" not in content and ADMIN_PW not in content, "")
        d = json.loads(content)
        check("存了 salt", bool(d.get("salt")), f"len={len(d.get('salt',''))}")
        check("存了 hash", bool(d.get("hash")), f"len={len(d.get('hash',''))}")

    # 逃生舱：登出
    st, b = s5.req("POST", "/api/admin/logout", b"{}")
    check("登出 → 200", st == 200, f"HTTP {st}")
    st, b = s5.req("GET", "/api/admin/overview")
    check("登出后失效 → 401", st == 401, f"HTTP {st}")

    # ---- 12. 公网来源拒绝 ----
    print("\n【12】公网来源拒绝管理后台")
    import threading
    # 用穿透域名 Host 模拟公网访问
    def raw(host):
        sk = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sk.settimeout(6)
        sk.connect(("127.0.0.1", PORT))
        r = (f"GET /api/admin/overview HTTP/1.1\r\nHost: {host}\r\n"
             "Connection: close\r\n\r\n")
        sk.sendall(r.encode())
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
        head = data.split(b"\r\n")[0].decode("latin1")
        try:
            return int(head.split()[1])
        except Exception:
            return 0

    # 先注册一个信任域名，模拟穿透
    s5.req("POST", "/api/admin/login", json.dumps({"password": "NewPass456"}).encode())
    st, b = s5.req("POST", "/api/admin/settings", json.dumps({"allowedHost": "frp.test.com"}).encode())
    st1 = raw("frp.test.com")
    check("穿透域名访管理 API → 403", st1 == 403, f"HTTP {st1}")
    st2 = raw("127.0.0.1")
    check("本机 Host → 放行（401 因未带 Cookie）", st2 == 401, f"HTTP {st2}")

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
    if os.path.isdir(bak_share):
        shutil.move(bak_share, share)
    if os.path.isdir(bak_data):
        shutil.move(bak_data, data_dir)
    p = os.path.join(PROJ, "_adm_test.log")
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
