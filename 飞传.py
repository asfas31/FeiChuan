#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
飞传 —— 局域网文件互传站（单文件 · 零依赖）
电脑运行本文件，手机连同一 WiFi 用浏览器扫码即可互传文件与文字。
用法：python 飞传.py [--port 8765] [--pin 1234|off]
"""
import atexit
import hashlib
import http.server
import ipaddress
import urllib.error
import json
import math
import os
import queue
import re
import secrets
import shutil
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
import zipfile
import zlib

# ---------------- 基本配置 ----------------
ROOT = os.path.dirname(os.path.abspath(__file__))
SHARE = os.path.join(ROOT, "共享文件夹")
os.makedirs(SHARE, exist_ok=True)
# 自动清理不直接删文件，而是移到这里（可恢复）—— 2026-10-09 修复「按 mtime 直接删除」的误删风险
TRASH_DIR = os.path.join(ROOT, "回收站")

ARGS = sys.argv[1:]
def arg_value(name, default):
    if name in ARGS:
        i = ARGS.index(name)
        if i + 1 < len(ARGS):
            return ARGS[i + 1]
    return default

try:
    PORT = int(arg_value("--port", "8765"))
except ValueError:
    PORT = 8765
if not (1 <= PORT <= 65535):
    # 越界端口会让 socketserver 抛 OverflowError（不是 OSError）；
    # --port 0 能绑上，但所有展示地址都会变成 :0/ —— 两者都在此拦掉。
    # 注意：这里早于 main() 里的 stdout.reconfigure()，所以只能用 GBK 也能编码的字符（别用 ⚠ 之类）
    print(f"  [!] --port 取值非法（{PORT}），已回退为 8765")
    PORT = 8765
ACCESS_KEY = secrets.token_hex(6)   # 访问密钥：链接带 ?key= 即可免输连接码（每次启动重新生成）
FRP_VERSION = "0.71.0"              # 内置下载的 frp 版本
FRP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "frp")
FRP_EXE = os.path.join(FRP_DIR, "frpc.exe")
FRP_CONF = os.path.join(FRP_DIR, "frpc.toml")
FRP_LOG = os.path.join(FRP_DIR, "frpc.log")
FRP = {"proc": None, "remoteHost": "", "remotePort": 0, "startedAt": 0, "lastErr": ""}
# 连接码：支持**多个并存**，输入任意一个都能通过。
#   --pin off              关闭连接码
#   --pin random           只用一个随机码
#   --pin 1234             只用一个固定码
#   --pin 1234,random      固定码 + 随机码同时有效（常用多个码用逗号分隔）
#   --pin 1234,abcd,random 任意组合
PIN_ARG = arg_value("--pin", "off")


def _pin_tokens():
    """把 --pin 参数解析成 (全部连接码, 其中的随机码) 两个列表（保持顺序去重）。

    2026-10-09 修复：随机码**未必在末位**（如 `--pin random,1234`）。此前用 `PINS[-1]`
    猜哪个是随机码，结果是「固定码被登记了 TTL、到期被删，而真随机码反而永不过期」；
    `--pin "1234, random"`（逗号后带空格）时随机码更是完全没被登记。"""
    out, randoms = [], []
    raw = (PIN_ARG or "").strip()
    if raw in ("off", ""):
        return out, randoms
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if part == "random":
            code = f"{secrets.randbelow(9000) + 1000}"
            if code and code not in out:
                out.append(code)
                randoms.append(code)
            continue
        if part and part not in out:
            out.append(part)
    return out, randoms


LOCK = threading.Lock()
FRP_LOCK = threading.Lock()   # 保护 FRP 状态字典与 frpc 子进程的启停（防并发双开）

# ---------- 通用常量 ----------
CHUNK = 65536                 # 流式读写分块大小
MB = 1024 * 1024
DAY = 86400                   # 一天的秒数
KEEP_FREE = 64 * MB           # 上传前预留的磁盘余量
SESSION_DAYS = 30             # 登录会话有效期（天）

PINS, _PIN_RANDOMS = _pin_tokens()   # 当前所有有效连接码（列表，保持顺序）+ 其中的随机码
# 随机码 → 生成时间戳。随机码有最长时效（RANDOM_PIN_TTL），过期后自动失效；
# 自定义码永久有效，不受影响。用 dict 而非 set 才能记录各自的有效期。
RANDOM_PINS = {}


def _parse_ttl():
    """解析随机码有效期。--pin-ttl 支持：
       10       → 10 分钟
       30m      → 30 分钟
       2h       → 2 小时
       1h30m    → 1 小时 30 分
       0 / off  → 永不过期
    默认 3 小时。"""
    raw = (arg_value("--pin-ttl", "3h") or "").strip().lower()
    if raw in ("0", "off", "never", "none"):
        return 0
    m = re.fullmatch(r"(?:(\d+)\s*h)?\s*(?:(\d+)\s*m?)?", raw)
    if not m or (not m.group(1) and not m.group(2)):
        return 3 * 3600
    h = int(m.group(1) or 0)
    mi = int(m.group(2) or 0)
    secs = h * 3600 + mi * 60
    return secs if secs > 0 else 3 * 3600


RANDOM_PIN_TTL = _parse_ttl()   # 随机连接码有效期（秒）；0 = 永不过期
for _c in _PIN_RANDOMS:         # 随机码由 _pin_tokens() 就地登记，不再按位置猜
    RANDOM_PINS[_c] = time.time()


def ttl_text(sec=None):
    """把秒数格式化成易读文本"""
    sec = RANDOM_PIN_TTL if sec is None else sec
    if not sec:
        return "永不过期"
    h, m = sec // 3600, (sec % 3600) // 60
    if h and m:
        return f"{h} 小时 {m} 分"
    if h:
        return f"{h} 小时"
    return f"{m} 分钟"


def pin_valid(code, now=None):
    """连接码是否仍然有效。
    自定义码永久有效；随机码超过 RANDOM_PIN_TTL 即失效（TTL=0 表示永不过期）。

    2026-10-09 修复：兜底不再是「只要不在 RANDOM_PINS 里就返回 True」（那等于任意码放行），
    改为「必须是当前生效的连接码」。本函数目前无调用点（校验走 handle_login 的逐码比较），
    保留它是为了让语义自洽，日后被复用时不会开出后门。"""
    now = time.time() if now is None else now
    with LOCK:
        if code not in PINS:
            return False
        if code in RANDOM_PINS:
            if not RANDOM_PIN_TTL:
                return True
            return (now - RANDOM_PINS[code]) < RANDOM_PIN_TTL
        return True


def pin_expired_list(now=None):
    """返回已过期的随机码列表（TTL=0 表示永不过期，恒返回空）。

    2026-10-09 修复：改为**在锁内**迭代 —— RANDOM_PINS 会被「管理员换码 / 增删码」的
    请求线程 clear()，锁外迭代会抛 RuntimeError: dictionary changed size during iteration。"""
    if not RANDOM_PIN_TTL:
        return []
    now = time.time() if now is None else now
    with LOCK:
        return [c for c, t in RANDOM_PINS.items() if (now - t) >= RANDOM_PIN_TTL]


def pin_purge_expired():
    """清掉已过期的随机码（从 PINS 与 RANDOM_PINS 中移除）。

    注意：threading.Lock 不可重入，所以这里直接持锁算过期，不再调 pin_expired_list()。"""
    if not RANDOM_PIN_TTL:
        return 0
    now = time.time()
    with LOCK:
        exp = [c for c, t in RANDOM_PINS.items() if (now - t) >= RANDOM_PIN_TTL]
        if not exp:
            return 0
        for c in exp:
            RANDOM_PINS.pop(c, None)
            if c in PINS:
                PINS.remove(c)
    return len(exp)


def pin_remaining(code):
    """随机码剩余有效秒数；自定义码或永不过期的随机码返回 None"""
    if code not in RANDOM_PINS:
        return None
    if not RANDOM_PIN_TTL:
        return None
    left = RANDOM_PIN_TTL - (time.time() - RANDOM_PINS[code])
    return max(0, int(left))


def pin_snapshot():
    """连接码状态快照（HTTP 接口、GUI、控制台共用一份口径）"""
    pin_purge_expired()
    with LOCK:
        codes = list(PINS)
    return {
        "codes": codes,
        "on": bool(codes),
        "min_len": min((len(str(c)) for c in codes), default=0),
        "max_len": max((len(str(c)) for c in codes), default=0),
        "count": len(codes),
        # 随机码剩余秒数取最小的那个，供前端倒计时提示
        "ttl": min((r for r in (pin_remaining(c) for c in codes) if r is not None),
                   default=None),
    }

sessions = {}          # token -> 过期时间
_sessions_gc = [0.0]   # 上次清理过期会话的时间戳（避免频繁遍历）
# ---------- 临时上传码（2026-10-09 新增）----------
# 需求：想请别人往共享文件夹传东西，但不想把连接码/密钥给出去，也不想让对方能下载或删文件。
# 做法：生成一个限时的 `?up=<token>` 链接（二维码），持有它的人**只能上传**：
#   · 有效期默认 30 分钟，可延长、可手动结束；
#   · 只放行 /api/upload/* 与 /api/upload/probe/*，其它接口一律仍按「未认证」处理；
#   · token 用 secrets 生成，比较用 compare_digest。
UPLOAD_TICKET = {"token": "", "expire": 0, "created": 0, "uploads": 0, "used": 0}


def _ticket_default_min():
    """临时上传码的默认时长（分钟）。`--ticket-min 10` 可改，允许 1~1440。"""
    try:
        v = int(arg_value("--ticket-min", "30"))
    except ValueError:
        v = 30
    return max(1, min(24 * 60, v))


TICKET_DEFAULT_MIN = _ticket_default_min()   # 生成时的默认有效期（分钟）
TICKET_MAX_MIN = 24 * 60                     # 最长可设到一天
TICKET_CHOICES = [(10, "10 分钟"), (30, "30 分钟"), (60, "1 小时"),
                  (120, "2 小时"), (360, "6 小时"), (720, "12 小时"), (1440, "24 小时")]
DEVICES = {}           # ip -> {ua, last, first}
DEVICE_NAMES = {}      # ip -> 用户自定义设备名
MSGS = []              # 消息历史 {id, ip, plat, text, sys, ts, to}
HISTORY = {"transfers": []}          # 传输动态（持久化）
SETTINGS = {"autocleanDays": 0}      # 自动清理设置
EXTRA_HOSTS = set()                  # 穿透/额外信任域名（Host 白名单）
PC_NAME = socket.gethostname()
START_TS = time.time()               # 进程启动时刻（管理后台显示运行时长）

# ---------- 本地持久化（消息/动态/设置） ----------
DATA_DIR = os.path.join(ROOT, "feichuan_data")
os.makedirs(DATA_DIR, exist_ok=True)
HISTORY_FILE = os.path.join(DATA_DIR, "history.json")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else default
    except (OSError, ValueError):
        return default


def _save_json(path, obj):
    """原子落盘：先写唯一临时文件，再 os.replace 替换。

    · 临时名带 pid + 线程 id —— 此前固定为 `path + ".tmp"`，两个线程并发写会写到
      同一个文件上，交错后经 os.replace 上线，可能得到半截 JSON（下次启动解析失败
      → 静默丢全部历史）。
    · 失败**不再静默**：磁盘满 / 权限 / 杀软占用都会打印出来（此前 except OSError: pass）。"""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError as e:
        print(f"  [!] 保存失败 {os.path.basename(path)}: {e}")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


# ================= 管理员后端：数据层与鉴权 =================
# 安全设计：
#   · 管理员密码与「连接码」完全独立，改连接码不影响管理员登录
#   · 密码以 PBKDF2-HMAC-SHA256 加盐哈希存储，绝不落明文
#   · 管理接口**仅允许局域网/本机来源**，公网（穿透）一律 403
#   · 管理会话独立 Cookie（ft_admin），默认 2 小时过期
ADMIN_FILE = os.path.join(DATA_DIR, "admin.json")
ADMIN_SESSION_HOURS = 2
ADMIN_PBKDF2_ROUNDS = 200_000
admin_sessions = {}          # token -> 过期时间戳
_admin_gc = [0.0]            # 上次清理时间
ADMIN = {
    "user": "admin",
    "salt": "",
    "hash": "",
    "createdAt": 0,
    "lastLogin": 0,
    "loginFails": {},        # ip -> [失败次数, 最后失败时间]
    "banned": [],            # 被封禁的来源 IP
}
ADMIN_AUTOGEN = ""           # 首次自动生成的明文密码（仅内存，用于控制台提示）


# ================= 接入限流（多维度） =================
# 目的：防止他人无限扫码/爆破连接码接入本机的共享。
# 四个维度相互独立，任一超限即拒绝：
#   ① 单 IP 登录失败次数   —— 防爆破（连接码只有 4 位时尤其重要）
#   ② 单 IP 成功接入频次   —— 防同一台设备反复重连占位
#   ③ 全局接入总数/小时    —— 防分布式（换 IP）刷量
#   ④ 同时在线设备数       —— 防一次涌入大量设备
# 白名单：本机 127.0.0.1 与 --admin-pass 不受任何限制（避免把自己锁死）。
LIMITS = {
    "failPerIp": 5,          # 单 IP 连续失败几次后锁定
    "failLockSec": 600,      # 锁定 10 分钟
    "authPerIpHour": 30,     # 单 IP 每小时最多成功接入次数
    "authPerHour": 200,      # 全局每小时最多成功接入次数
    "maxDevices": 20,        # 同时在线设备上限
}
RATE = {
    "ipFails": {},           # ip -> [失败次数, 最后失败时间]
    "ipAuths": [],           # [(时间戳, ip)] 成功接入记录（保留 1 小时）
    "globalAuths": [],       # [时间戳] 全局成功接入记录（保留 1 小时）
}
_WHITELIST_IPS = ("127.0.0.1", "::1", "localhost")


def _rate_trim(now=None):
    """清理 1 小时前的记录（在锁内调用）。

    2026-10-09：除接入记录外也裁掉 ipFails —— 此前只清理"当前请求 IP"的条目，
    换 IP 刷失败就能让这个字典无界增长。"""
    now = time.time() if now is None else now
    cut = now - 3600
    RATE["ipAuths"] = [x for x in RATE["ipAuths"] if x[0] > cut]
    RATE["globalAuths"] = [x for x in RATE["globalAuths"] if x > cut]
    if len(RATE["ipFails"]) > 1000:
        lock_cut = now - LIMITS["failLockSec"]
        RATE["ipFails"] = {i: v for i, v in RATE["ipFails"].items()
                           if v[1] > lock_cut or v[0] >= LIMITS["failPerIp"]}


def rate_check(ip):
    """接入前检查。返回 None 表示放行，否则返回拒绝原因文本。

    ⚠ 安全要点（2026-10-09 修复）：穿透流量的源 IP 恒为 127.0.0.1，
    所以 `_WHITELIST_IPS` **只能豁免「接入配额」，绝不能让「失败锁定」也豁免** ——
    否则公网攻击者可无限爆破 4 位连接码（此前正是如此）。
    阈值 0 表示「该项不限制」（与 maxDevices 的语义一致）。"""
    skip_quota = ip in _WHITELIST_IPS
    now = time.time()
    with LOCK:
        _rate_trim(now)
        fails, last = RATE["ipFails"].get(ip, [0, 0])
        if LIMITS["failPerIp"] and fails >= LIMITS["failPerIp"] and now - last < LIMITS["failLockSec"]:
            left = int(LIMITS["failLockSec"] - (now - last))
            return f"失败次数过多，请 {left // 60 + 1} 分钟后再试"
        if now - last >= LIMITS["failLockSec"]:
            RATE["ipFails"].pop(ip, None)
        if skip_quota:
            return None
        n_ip = sum(1 for _t, i in RATE["ipAuths"] if i == ip)
        if LIMITS["authPerIpHour"] and n_ip >= LIMITS["authPerIpHour"]:
            return f"本设备 1 小时内接入次数已达上限（{LIMITS['authPerIpHour']} 次）"
        if LIMITS["authPerHour"] and len(RATE["globalAuths"]) >= LIMITS["authPerHour"]:
            return f"本机 1 小时内接入次数已达上限（{LIMITS['authPerHour']} 次），请稍后再试"
    return None


def rate_fail(ip):
    """记录一次失败。

    不豁免回环来源（穿透流量就是 127.0.0.1）—— 这是连接码爆破防护的唯一防线。"""
    now = time.time()
    with LOCK:
        fails, _ = RATE["ipFails"].get(ip, [0, 0])
        RATE["ipFails"][ip] = [fails + 1, now]


def rate_success(ip):
    """记录一次成功接入"""
    now = time.time()
    with LOCK:
        RATE["ipFails"].pop(ip, None)
        RATE["ipAuths"].append((now, ip))
        RATE["globalAuths"].append(now)
        _rate_trim(now)


def rate_online_count():
    """当前在线设备数（5 分钟内有活动）"""
    now = time.time()
    with LOCK:
        return sum(1 for d in DEVICES.values() if now - d.get("last", 0) < 300)


def rate_status():
    """限流状态快照（管理后台展示）"""
    now = time.time()
    with LOCK:
        _rate_trim(now)
        n_ip = {}
        for _t, i in RATE["ipAuths"]:
            n_ip[i] = n_ip.get(i, 0) + 1
        return {
            "limits": dict(LIMITS),
            "globalAuthsLastHour": len(RATE["globalAuths"]),
            "ipAuthsLastHour": n_ip,
            "lockedIps": {ip: int(LIMITS["failLockSec"] - (now - v[1]))
                          for ip, v in RATE["ipFails"].items()
                          if v[0] >= LIMITS["failPerIp"] and now - v[1] < LIMITS["failLockSec"]},
            "online": sum(1 for d in DEVICES.values() if now - d.get("last", 0) < 300),
        }


def rate_reset():
    """清空所有限流记录（管理员手动解锁）"""
    with LOCK:
        RATE["ipFails"].clear()
        RATE["ipAuths"].clear()
        RATE["globalAuths"].clear()


def rate_set(limits):
    """管理员调整限流阈值（0 表示该项不限制）"""
    for k, v in (limits or {}).items():
        if k in LIMITS:
            try:
                LIMITS[k] = max(0, int(v))
            except (TypeError, ValueError):
                pass
    with LOCK:
        _rate_trim()
    return dict(LIMITS)


def _admin_hash(password, salt_hex):
    """PBKDF2-HMAC-SHA256，返回十六进制摘要"""
    salt = bytes.fromhex(salt_hex) if salt_hex else b""
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ADMIN_PBKDF2_ROUNDS)
    return dk.hex()


def admin_set_password(password, save=True):
    """设置管理员密码（存盐+哈希，不存明文）"""
    salt_hex = secrets.token_hex(16)
    ADMIN["salt"] = salt_hex
    ADMIN["hash"] = _admin_hash(password, salt_hex)
    ADMIN["createdAt"] = int(time.time())
    if save:
        save_admin()
    return True


def admin_check_password(password):
    """常量时间校验管理员密码"""
    if not ADMIN["hash"]:
        return False
    try:
        return secrets.compare_digest(_admin_hash(password, ADMIN["salt"]), ADMIN["hash"])
    except Exception:
        return False


def save_admin():
    """持久化管理员配置（不含明文密码）"""
    with LOCK:
        data = {
            "user": ADMIN["user"],
            "salt": ADMIN["salt"],
            "hash": ADMIN["hash"],
            "createdAt": ADMIN["createdAt"],
            "lastLogin": ADMIN["lastLogin"],
            "banned": sorted(ADMIN["banned"]),
        }
    _save_json(ADMIN_FILE, data)


def _admin_load():
    """启动时载入管理员配置。

    密码优先级：
      1. 显式传了 --admin-pass  → 每次启动都**重置**为该密码（明确的"重置"语义）
      2. 否则沿用已保存的密码；文件不存在时自动生成 12 位随机密码
    """
    global ADMIN_AUTOGEN
    d = _load_json(ADMIN_FILE, {})
    forced = arg_value("--admin-pass", "").strip()
    if d.get("hash"):
        ADMIN["user"] = str(d.get("user") or "admin")[:32]
        ADMIN["salt"] = str(d.get("salt") or "")
        ADMIN["hash"] = str(d.get("hash") or "")
        ADMIN["createdAt"] = int(d.get("createdAt") or 0)
        ADMIN["lastLogin"] = int(d.get("lastLogin") or 0)
        b = d.get("banned")
        if isinstance(b, list):
            ADMIN["banned"] = [str(x)[:64] for x in b]
        if forced:
            # 显式指定 → 强制重置（用户以为"传了就能改"，那就让它真的能改）
            admin_set_password(forced)
            admin_sessions.clear()
            ADMIN_AUTOGEN = forced
            return True
        return False              # 已有密码，沿用
    # 首次运行：生成密码（--admin-pass 优先）
    pwd = forced or secrets.token_urlsafe(9)
    ADMIN["user"] = arg_value("--admin-user", "admin").strip()[:32] or "admin"
    admin_set_password(pwd)
    ADMIN_AUTOGEN = pwd
    return True


def admin_new_session():
    """新建管理员会话，返回 Set-Cookie 值"""
    tok = secrets.token_hex(24)
    now = time.time()
    with LOCK:
        admin_sessions[tok] = now + ADMIN_SESSION_HOURS * 3600
        # 顺手清理过期会话
        if len(admin_sessions) > 50 or (admin_sessions and now - _admin_gc[0] > 300):
            _admin_gc[0] = now
            for k in [k for k, v in admin_sessions.items() if v <= now]:
                admin_sessions.pop(k, None)
    return f"ft_admin={tok}; Path=/; HttpOnly; SameSite=Strict; Max-Age={ADMIN_SESSION_HOURS * 3600}"


def admin_session_ok(handler):
    """校验管理员会话 Cookie"""
    tok = parse_cookies(handler).get("ft_admin", "")
    if not tok:
        return False
    now = time.time()
    with LOCK:
        exp = admin_sessions.get(tok, 0)
    return exp > now


def admin_kick_all():
    """踢出全部管理员会话（改密码时调用）"""
    with LOCK:
        n = len(admin_sessions)
        admin_sessions.clear()
    return n


def admin_login_guard(ip):
    """登录失败限流：同一 IP 连续失败 5 次后锁 10 分钟。返回剩余锁定秒数。"""
    now = time.time()
    with LOCK:
        fails, last = ADMIN["loginFails"].get(ip, [0, 0])
        if fails >= 5 and now - last < 600:
            return int(600 - (now - last))
        if now - last > 600:
            ADMIN["loginFails"].pop(ip, None)
        return 0


def admin_login_fail(ip):
    now = time.time()
    with LOCK:
        fails, _ = ADMIN["loginFails"].get(ip, [0, 0])
        ADMIN["loginFails"][ip] = [fails + 1, now]


def admin_login_ok(ip):
    with LOCK:
        ADMIN["loginFails"].pop(ip, None)
        ADMIN["lastLogin"] = int(time.time())
    save_admin()


_h = _load_json(HISTORY_FILE, {"messages": [], "transfers": []})
MSGS = [m for m in _h.get("messages", []) if isinstance(m, dict) and isinstance(m.get("id"), int)]
MSG_ID = max((m["id"] for m in MSGS), default=0)
HISTORY["transfers"] = [t for t in _h.get("transfers", []) if isinstance(t, dict)][-300:]
_s = _load_json(SETTINGS_FILE, {})
_acd = _s.get("autocleanDays")
# 排除 bool：isinstance(True, int) 为真，settings.json 里写成 `true` 会被当成「保留 1 天」
# 而**静默开启**自动清理，进而删文件
if isinstance(_acd, int) and not isinstance(_acd, bool):
    SETTINGS["autocleanDays"] = _acd
if isinstance(_s.get("deviceNames"), dict):
    DEVICE_NAMES = {k: str(v)[:24] for k, v in _s["deviceNames"].items()}
_HOST_RE = re.compile(r"[a-z0-9]([a-z0-9.\-]{0,251}[a-z0-9])?")


def host_valid(h):
    """信任域名白名单校验：只接受域名/IP 字符，防止污染 Host 检查"""
    return bool(h and _HOST_RE.fullmatch(h))


_ah = _s.get("allowedHosts")
if isinstance(_ah, list):
    EXTRA_HOSTS.update(str(h).strip().lower() for h in _ah
                       if host_valid(str(h).strip().lower()))
# CLI: --host 可重复出现（内网穿透域名白名单），并持久化
_i = 0
_cli_hosts = []
while _i < len(ARGS):
    if ARGS[_i] == "--host" and _i + 1 < len(ARGS):
        _cli_hosts.append(ARGS[_i + 1])
        _i += 2
    else:
        _i += 1
if _cli_hosts:
    for _h2 in _cli_hosts:
        _h2 = _h2.strip().lower()
        if host_valid(_h2):
            EXTRA_HOSTS.add(_h2)
        elif _h2:
            print(f"  ⚠ 忽略非法域名：{_h2}（只允许字母数字点横线）")
    _s["allowedHosts"] = sorted(EXTRA_HOSTS)
    _save_json(SETTINGS_FILE, _s)


def save_history():
    with LOCK:
        _save_json(HISTORY_FILE, {"messages": MSGS[-500:], "transfers": HISTORY["transfers"]})


def save_settings():
    """落盘设置。

    2026-10-09 修复：此前只写 autocleanDays + deviceNames，**把 allowedHosts 覆盖掉了** ——
    于是「改一次设备名 / 调一次清理天数 / 加一次信任域名」之后，穿透域名白名单就静默变空，
    下次不带 --host 启动时公网访问会突然 403。现在一并写回。"""
    with LOCK:
        _save_json(SETTINGS_FILE, {"autocleanDays": SETTINGS.get("autocleanDays", 0),
                                   "deviceNames": DEVICE_NAMES,
                                   "allowedHosts": sorted(EXTRA_HOSTS)})


def ua_plat(ua):
    if "iPhone" in ua or "iPad" in ua:
        return "iOS"
    if "Android" in ua:
        return "Android"
    if "Windows" in ua:
        return "Windows"
    if "Mac" in ua:
        return "Mac"
    return "其他"


def push_msg(handler, text, sys=False, to=None):
    """往消息流里加一条（sys=True 为系统播报；to=目标 ip，None/'all' 为广播）"""
    global MSG_ID
    ua = handler.headers.get("User-Agent", "") if handler else ""
    ip = handler.client_address[0] if handler else "系统"
    with LOCK:
        MSG_ID += 1
        MSGS.append({"id": MSG_ID, "ip": ip, "plat": ua_plat(ua) if handler else "系统",
                     "text": text, "sys": sys, "ts": int(time.time()), "to": to})
        del MSGS[:-500]
    save_history()


EVENTS = queue.Queue()
ALERTS = queue.Queue()


def log_event(text, alert=False):
    EVENTS.put(text)
    if alert:
        ALERTS.put(text)
    with LOCK:
        HISTORY["transfers"].append({"ts": int(time.time()), "text": text})
        del HISTORY["transfers"][:-300]
        snap = {"messages": list(MSGS[-500:]), "transfers": list(HISTORY["transfers"])}
    # 落盘移到锁外：写盘是慢操作，持锁会连带拖住所有请求线程；
    # 而 _save_json 已改用「带线程 id 的唯一临时名」，锁外并发写也不会互相踩踏
    _save_json(HISTORY_FILE, snap)
    try:
        print("  " + text)
    except Exception:
        pass  # 重定向到 GBK 管道时 emoji 会抛 UnicodeEncodeError，静默忽略


# ---------- 二维码生成（Python 版，逻辑与网页版一致，已对照标准库验证） ----------
_QR_ECC_FB = [-1, 10, 16, 26, 18, 24, 16, 18]   # ECC-M 各版本校验码字数 (v1..v6)
_QR_ECC_NB = [-1, 1, 1, 1, 2, 2, 4, 4]          # 各版本分块数


def _qr_raw_cw(ver):
    r = (16 * ver + 128) * ver + 64
    if ver >= 2:
        n = ver // 7 + 2
        r -= (25 * n - 10) * n - 55
        if ver >= 7:
            r -= 36
    return r // 8


def _qr_data_cw(ver):
    return _qr_raw_cw(ver) - _QR_ECC_FB[ver] * _QR_ECC_NB[ver]


def _rs_mul(x, y):
    z = 0
    for i in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z & 0xFF


def _rs_divisor(deg):
    result = [0] * deg
    result[deg - 1] = 1
    root = 1
    for _ in range(deg):
        for j in range(deg):
            result[j] = _rs_mul(result[j], root)
            if j + 1 < deg:
                result[j] ^= result[j + 1]
        root = _rs_mul(root, 0x02)
    return result


def _rs_remainder(data, divisor):
    result = [0] * len(divisor)
    for b in data:
        factor = b ^ result.pop(0)
        result.append(0)
        for i, cof in enumerate(divisor):
            result[i] ^= _rs_mul(cof, factor)
    return result


def _qr_penalty(modules, size):
    total = 0
    dark = sum(1 for y in range(size) for x in range(size) if modules[y][x])
    total += int(abs(dark / (size * size) * 100 - 50) // 5) * 10
    def runs(get):
        t = 0
        for a in range(size):
            run, prev = 1, get(a, 0)
            for b in range(1, size):
                cur = get(a, b)
                if cur == prev:
                    run += 1
                    if run == 5:
                        t += 3
                    elif run > 5:
                        t += 1
                else:
                    run = 1
                prev = cur
        return t
    total += runs(lambda a, b: modules[a][b])
    total += runs(lambda a, b: modules[b][a])
    for y in range(size - 1):
        for x in range(size - 1):
            v = modules[y][x]
            if v == modules[y][x + 1] == modules[y + 1][x] == modules[y + 1][x + 1]:
                total += 3
    def scan(get):
        t = 0
        for a in range(size):
            s = "".join("1" if get(a, b) else "0" for b in range(size))
            if "10111010000" in s:
                t += 40
            if "00001011101" in s:
                t += 40
        return t
    total += scan(lambda a, b: modules[a][b])
    total += scan(lambda a, b: modules[b][a])
    return total


def qr_matrix(text, mask=None):
    """生成二维码布尔矩阵（ECC-M，v1~6）；mask=None 自动选最优；失败返回 None"""
    data = text.encode("utf-8")
    ver = 1
    while ver <= 6 and len(data) + 2 > _qr_data_cw(ver):
        ver += 1
    if ver > 6:
        return None
    cap_bits = _qr_data_cw(ver) * 8
    bits = []
    def push(val, n):
        for i in range(n - 1, -1, -1):
            bits.append((val >> i) & 1)
    push(4, 4)
    push(len(data), 8)
    for b in data:
        push(b, 8)
    push(0, min(4, cap_bits - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    pads = (0xEC, 0x11)
    i = 0
    while len(bits) < cap_bits:
        push(pads[i % 2], 8)
        i += 1
    cw = []
    for k in range(0, len(bits), 8):
        v = 0
        for j in range(8):
            v = (v << 1) | bits[k + j]
        cw.append(v)
    nb = _QR_ECC_NB[ver]
    deg = _QR_ECC_FB[ver]
    div = _rs_divisor(deg)
    per_short = len(cw) // nb
    num_long = len(cw) % nb
    num_short = nb - num_long
    blocks = []
    k = 0
    for b in range(nb):
        dlen = per_short + (1 if b >= num_short else 0)
        dat = cw[k:k + dlen]
        k += dlen
        ecc = _rs_remainder(dat, div)
        if any(_rs_remainder(dat + ecc, div)):
            return None  # 自检失败
        blocks.append((dat, ecc))
    out = []
    for i in range(per_short + 1):
        for j in range(nb):
            if i < per_short + (1 if j >= num_short else 0):
                out.append(blocks[j][0][i])
    for i in range(deg):
        for j in range(nb):
            out.append(blocks[j][1][i])
    size = 17 + 4 * ver

    def build(m):
        modules = [[False] * size for _ in range(size)]
        fn = [[False] * size for _ in range(size)]
        def set_fn(x, y, dark):
            modules[y][x] = dark
            fn[y][x] = True
        def finder(cx, cy):
            for dy in range(-4, 5):
                for dx in range(-4, 5):
                    x, y = cx + dx, cy + dy
                    if 0 <= x < size and 0 <= y < size:
                        set_fn(x, y, max(abs(dx), abs(dy)) not in (2, 4))
        finder(3, 3)
        finder(size - 4, 3)
        finder(3, size - 4)
        for i in range(8, size - 8):
            if not fn[6][i]:
                set_fn(i, 6, i % 2 == 0)
            if not fn[i][6]:
                set_fn(6, i, i % 2 == 0)
        if ver > 1:
            num_align = ver // 7 + 2
            step = math.ceil((ver * 4 + 4) / (num_align * 2 - 2)) * 2
            pos = [6]
            p = size - 7
            while len(pos) < num_align:
                pos.insert(1, p)
                p -= step
            for ay in pos:
                for ax in pos:
                    if fn[ay][ax]:
                        continue
                    for dy in range(-2, 3):
                        for dx in range(-2, 3):
                            set_fn(ax + dx, ay + dy, max(abs(dx), abs(dy)) != 1)
        def draw_format(mk):
            d = (0 << 3) | mk
            rem = d
            for _ in range(10):
                rem = (rem << 1) ^ ((rem >> 9) * 0x537)
            bits_f = ((d << 10) | rem) ^ 0x5412
            for i in range(6):
                set_fn(8, i, (bits_f >> i) & 1)
            set_fn(8, 7, (bits_f >> 6) & 1)
            set_fn(8, 8, (bits_f >> 7) & 1)
            set_fn(7, 8, (bits_f >> 8) & 1)
            for i in range(9, 15):
                set_fn(14 - i, 8, (bits_f >> i) & 1)
            for i in range(8):
                set_fn(size - 1 - i, 8, (bits_f >> i) & 1)
            for i in range(8, 15):
                set_fn(8, size - 15 + i, (bits_f >> i) & 1)
            set_fn(8, size - 8, True)
        draw_format(m)
        def mask_ok(mk, x, y):
            if mk == 0: return (x + y) % 2 == 0
            if mk == 1: return y % 2 == 0
            if mk == 2: return x % 3 == 0
            if mk == 3: return (x + y) % 3 == 0
            if mk == 4: return (x // 3 + y // 2) % 2 == 0
            if mk == 5: return (x * y) % 2 + (x * y) % 3 == 0
            if mk == 6: return ((x * y) % 2 + (x * y) % 3) % 2 == 0
            return ((x + y) % 2 + (x * y) % 3) % 2 == 0
        i2 = 0
        right = size - 1
        while right >= 1:
            if right == 6:
                right = 5
            for vert in range(size):
                for j in range(2):
                    x = right - j
                    upward = ((right + 1) & 2) == 0
                    y = size - 1 - vert if upward else vert
                    if not fn[y][x]:
                        dark = False
                        if i2 < len(out) * 8:
                            dark = ((out[i2 >> 3] >> (7 - (i2 & 7))) & 1) == 1
                        modules[y][x] = dark != mask_ok(m, x, y)
                        if i2 < len(out) * 8:
                            i2 += 1
            right -= 2
        return modules

    if mask is not None:
        return build(mask)
    best, best_pen = None, None
    for m in range(8):
        mm = build(m)
        pen = _qr_penalty(mm, size)
        if best_pen is None or pen < best_pen:
            best, best_pen = mm, pen
    return best


# 明确的可信局域网网段（RFC 1918 私有地址 + 回环 + 链路本地）。
# 不用 ipaddress 的 is_private —— 它把文档段(192.0.2.0/24 等)、保留段、
# 0.0.0.0、255.255.255.255 也判为 private，用作免鉴权依据过于宽松。
_LAN_NETS = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8",        # 回环
    "10.0.0.0/8",         # RFC 1918
    "172.16.0.0/12",      # RFC 1918
    "192.168.0.0/16",     # RFC 1918
    "169.254.0.0/16",     # 链路本地
    "::1/128",            # IPv6 回环
    "fc00::/7",           # IPv6 唯一本地地址
    "fe80::/10",          # IPv6 链路本地
))


def is_lan_ip(ip):
    """判断来源 IP 是否属于「局域网 / 本机」（仅看 IP，不看 Host）。
    注意：穿透流量经本机 frpc 转发时源 IP 也是 127.0.0.1，
    因此不能单独用它判定可信，必须配合 Host（见 Handler.is_lan_source）。"""
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    return any(addr in net for net in _LAN_NETS if net.version == addr.version)


def is_loopback_ip(ip):
    """是否回环地址（127.0.0.0/8 或 ::1）。

    单独成函数的原因：回环既可能是本机浏览器/GUI，也可能是 **frpc 转发进来的公网来客**
    （源 IP 同为 127.0.0.1，无法区分），所以它只能用来说明「必须凭据」，
    绝不能当作「可信局域网」的依据（见 Handler.is_lan_source）。"""
    if not ip:
        return False
    try:
        return ipaddress.ip_address(ip.split("%")[0]).is_loopback
    except ValueError:
        return False


def _is_junction(path):
    """是否是 Windows junction（目录联接）。

    `mklink /J` 创建的 junction 不是符号链接（ntpath.islink 返回 False），
    os.walk 默认会进入并遍历 —— 自动清理若不排除它，删除范围会越出共享文件夹。"""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    tag = getattr(st, "st_reparse_tag", 0)
    if tag:
        return tag == 0xA0000003        # IO_REPARSE_TAG_MOUNT_POINT
    return os.path.islink(path)


def hostname_of(hostport):
    """从 Host 头取出主机名（去掉端口，统一小写）"""
    return (hostport or "").split(":")[0].strip().lower().rstrip(".")


_LAN_IPS_CACHE = {"t": 0.0, "ips": []}


def lan_ips():
    """本机局域网 IP 列表。

    2026-10-09 加 30 秒缓存：本函数每次要做一次 UDP connect + 一次 getaddrinfo，
    而它在鉴权链上会被调多次（host_ok / is_lan_source 各一次），手机端 2~3 秒一轮询
    就会放大成每秒十几次网络系统调用。"""
    now = time.time()
    if _LAN_IPS_CACHE["ips"] and now - _LAN_IPS_CACHE["t"] < 30:
        return list(_LAN_IPS_CACHE["ips"])
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("223.5.5.5", 80))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                ips.add(ip)
    except OSError:
        pass
    out = sorted(ips)
    _LAN_IPS_CACHE["t"] = now
    _LAN_IPS_CACHE["ips"] = out
    return list(out)


def share_walk():
    """遍历共享目录，产出 (绝对路径, 相对路径)；相对路径统一用 / 分隔。
    列表、打包、管理后台、自动清理共用同一口径，避免各处行为不一致。"""
    for root2, _dirs, files2 in os.walk(SHARE):
        for f in files2:
            fp = os.path.join(root2, f)
            yield fp, os.path.relpath(fp, SHARE).replace("\\", "/")


def safe_rel_path(name):
    """路径净化：允许子目录（a/b/c.txt），拒绝穿越与非法字符。
    返回路径片段列表，非法时返回 None。"""
    name = urllib.parse.unquote(name).replace("\\", "/")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts) or len(parts) > 12:
        return None
    out = []
    for p in parts:
        p = re.sub(r'[<>:"|?*\x00-\x1f]', "_", p)
        # 仅去掉首尾空白与尾部点（Windows 不允许尾随点/空格），
        # 不要 strip(".") —— 那会把 .hidden 这类文件名的前导点一并吃掉
        p = p.strip().rstrip(". ")
        if p and p not in (".", ".."):
            # 2026-10-09 修复：先截断、再清尾随点 —— 此前顺序相反，
            # 121 字符的名字截断后正好以 "." 结尾，被 Win32 静默剥离后又与别的文件撞名
            q = p[:120].rstrip(". ")
            if q:
                out.append(q)
    return out or None


def parse_cookies(handler):
    out = {}
    raw = handler.headers.get("Cookie", "")
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60   # 半开连接 / 卡死的客户端 60 秒后自动释放线程

    # ---------- 基础 ----------
    def log_message(self, fmt, *args):
        pass  # 安静模式，重要事件单独打印

    def new_session_cookie(self, days=30):
        """新建一个会话并返回 Set-Cookie 头（多处登录逻辑共用）"""
        tok = secrets.token_hex(8)
        with LOCK:
            sessions[tok] = time.time() + days * DAY
        return f"ft_token={tok}; Path=/; HttpOnly; Max-Age={days * DAY}"

    def reject_bad_host(self):
        """Host 校验失败时统一回 403（GET/PUT/POST/DELETE 共用）。
        返回 True 表示已拒绝，调用方应立即 return。"""
        if self.host_ok():
            return False
        bad = (self.headers.get("Host") or "").split(":")[0]
        self.send_json({"ok": False,
                        "err": f"bad host: {bad}（把该域名加入信任：python 飞传.py --host {bad}）"}, 403)
        return True

    def require_auth(self, drain=False):
        """未通过认证时统一回 401。返回 True 表示已拒绝，调用方应立即 return。
        drain=True 用于有请求体的方法（PUT），需先排空以免污染 keep-alive。"""
        if self.authed():
            return False
        if drain and not self.drain_body():
            self.close_connection = True   # 巨型请求体不排空，直接断开
        self.send_json({"ok": False, "need": True}, 401)
        return True

    def send_json(self, obj, code=200, cookie=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def parse_json_body(self, body):
        """解析 POST 的 JSON 体；失败返回 None（调用方统一回 400 参数错误）"""
        try:
            d = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return d if isinstance(d, dict) else None

    def not_found(self):
        """统一的 404 响应（GET/PUT/POST/DELETE 共用）。

        2026-10-09 修复：此前误写成 `return self.not_found()` —— 自我递归，
        未匹配路由会抛 RecursionError、连接被断，客户端连 404 都收不到。"""
        return self.send_json({"ok": False, "err": "not found"}, 404)

    def send_bytes(self, body, ctype, cache=None, code=200):
        """发送原始字节响应（图标 / manifest / sw.js / 下载等共用）"""
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if cache:
            self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, html, code=200, cookie=None):
        body = html.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # 2026-10-09 新增：页面级 CSP。此前只有「下载的 html/svg/js 内联预览」有 sandbox，
        # 页面自身没有任何 CSP —— 一旦某处 innerHTML 拼进了未净化数据，脚本就直接执行。
        # 这里保留 'unsafe-inline'（页面是内联 script/style 的单文件结构），但封掉外域脚本、
        # iframe、插件与数据外带通道，把 XSS 的可利用面显著收窄。
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                         "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                         "media-src 'self' blob:; connect-src 'self'; object-src 'none'; "
                         "base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        self.send_header("X-Content-Type-Options", "nosniff")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def is_lan_source(self):
        """是否可信的局域网来源（免密钥）。

        ⚠ 安全要点（2026-10-09 修复 P0）：**不能用 Host 头判断来源是否可信** ——
        Host 由客户端随意填写，而穿透流量经本机 frpc 转发后源 IP 恒为 127.0.0.1
        （见本文件 is_lan_ip 的说明）。此前的判定是「Host 不是穿透域名就按源 IP 判」，
        于是公网攻击者只要发一行 `Host: 127.0.0.1`，源 IP（127.0.0.1）就被当成局域网
        → 全站免密钥，还能从 /api/session 直接拿走万能访问密钥。现改为：
          · Host 是已登记穿透域名            → 公网（必须凭据）
          · Host 不是本机/机器名/内网 IP     → 公网（保守处理）
          · **源 IP 是回环                    → 一律不可信**（本机与 frpc 转发无法区分，宁可要凭据）
          · 其余内网来源（真·同网设备）      → 免密钥
        """
        src = self.client_address[0]
        host = hostname_of(self.headers.get("Host"))
        with LOCK:
            extra = set(EXTRA_HOSTS)
        if host and host in extra:
            return False          # 经穿透域名访问 → 视为公网
        if host and host not in ("127.0.0.1", "localhost") and host != PC_NAME.lower():
            # Host 既不是本机也不是内网 IP：可能是未登记的穿透域名，保守判为公网
            if host not in {ip.lower() for ip in lan_ips()}:
                return False
        if is_loopback_ip(src):
            return False          # 回环 = 本机 或 frpc 转发，不能作为免密钥依据
        return is_lan_ip(src)

    def key_ok(self):
        """链接携带访问密钥（?key=xxx）即可通过认证——密钥只在电脑端控制台/GUI 展示，
        且 /api/session 只对本机请求下发（防止远程设备拿到后绕过 PIN）"""
        m = re.search(r"[?&]key=([0-9a-f]{6,32})", self.path)
        return bool(m and secrets.compare_digest(m.group(1), ACCESS_KEY))

    def authed(self):
        # 局域网内免密钥免连接码：同一 WiFi 下打开网址即可直接用，
        # 既能扫二维码，也能直接手输地址。公网（穿透）来源仍需凭据。
        if self.is_lan_source():
            return True
        with LOCK:
            no_pin = not PINS
        if no_pin:
            return True
        tok = parse_cookies(self).get("ft_token", "")
        now = time.time()
        with LOCK:
            exp = sessions.get(tok, 0)
            # 顺带清理过期会话，避免每次带 ?key= 访问都堆积 token（无界内存增长）
            if len(sessions) > 200 or (sessions and now - _sessions_gc[0] > 300):
                _sessions_gc[0] = now
                for k in [k for k, v in sessions.items() if v <= now]:
                    sessions.pop(k, None)
                if len(sessions) > 500:
                    for k in sorted(sessions, key=lambda k: sessions[k])[:len(sessions) - 200]:
                        sessions.pop(k, None)
        if exp > now:
            return True
        if self.key_ok():
            return True
        return False

    def upload_ticket_ok(self):
        """URL 里的临时上传码是否有效（2026-10-09 新增）。

        注意：它**不等于**完整认证 —— 只说明"这个请求带着一张有效的临时上传码"，
        实际能做什么由 upload_only_ok() 限定。"""
        m = re.search(r"[?&]up=([A-Za-z0-9_\-]{8,80})", self.path)
        if not m:
            return False
        with LOCK:
            tok, exp = UPLOAD_TICKET["token"], UPLOAD_TICKET["expire"]
        if not tok or exp <= time.time():
            return False
        return secrets.compare_digest(m.group(1), tok)

    def upload_only_ok(self):
        """临时上传码**只**放行上传相关接口（probe 是前端断点续传探测用的）。

        这样"请别人传文件"就不必把连接码或万能密钥交出去：他扫的码过期即废，
        而且就算他手改 URL 去请求 /api/list、/api/download、/api/file 也一样拿不到。"""
        if not self.upload_ticket_ok():
            return False
        path = self.path.split("?")[0]
        return path.startswith("/api/upload/")

    def host_ok(self):
        """CSRF 加固：Host 必须是本机地址/机器名/局域网 IP/白名单里的穿透域名。
        关键：局域网类 Host 只接受"局域网来源"（排除经穿透域名进来的流量），
        否则公网攻击者可伪造 `Host: 192.168.x.x` 骗过校验。"""
        host = hostname_of(self.headers.get("Host"))
        if not host:
            return False
        with LOCK:
            extra = set(EXTRA_HOSTS)
        # 已登记的穿透域名：允许（认证交给 authed 处理）
        if host in extra:
            return True
        # 本机 / 机器名 / 局域网 IP：Host 合法即通过
        # （本函数只管「Host 是否合法」这一层 CSRF 防护；免不免密钥由 authed()/is_lan_source()
        #   决定。若这里也要求 is_lan_source，本机浏览器用 127.0.0.1 打开会被 403）
        if host in ("127.0.0.1", "localhost") or host == PC_NAME.lower():
            return True
        if host in {ip.lower() for ip in lan_ips()}:
            return True
        return False

    ACCESS_GAP = 600   # 距上次活动超过 10 分钟，视为"一次新接入"（用于限流计数）

    def track(self):
        """记录设备活动。返回 True 表示这是一次「新接入」（用于限流计数）。

        扫码免密钥接入没有登录动作，所以用「间隔」判定接入：
        同一 IP 距上次活动超过 ACCESS_GAP 秒，才算一次新的接入，避免
        一个页面里的几十个请求被重复计数。
        """
        ip = self.client_address[0]
        ua = self.headers.get("User-Agent", "")
        now = time.time()
        with LOCK:
            d = DEVICES.get(ip)
            fresh = (d is None) or (now - d.get("last", 0) > self.ACCESS_GAP)
            if d is None:
                d = DEVICES[ip] = {"first": now}
            d["ua"] = ua
            d["last"] = now
            # 清理长期不活跃设备，避免 DEVICES 无界增长
            if len(DEVICES) > 200:
                for k in [k for k, v in DEVICES.items() if now - v.get("last", 0) > 3600]:
                    DEVICES.pop(k, None)
        if fresh:
            rate_success(ip)
        return fresh

    def rate_guard(self):
        """接入限流：超限则拒绝。返回 True 表示已拒绝，调用方应立即 return。

        管理后台路径（/admin、/api/admin/*）**不受接入限流影响** ——
        否则攻击者只要狂发失败请求，就能把管理员一起锁在门外（拒绝服务）。
        管理接口有自己的鉴权与登录失败限流。
        """
        path = self.path.split("?")[0]
        if path.startswith("/api/admin/") or path in ("/admin", "/admin/", "/admin.html"):
            return False
        ip = self.client_address[0]
        # 同时在线设备数上限（只对非白名单来源生效）
        if ip not in _WHITELIST_IPS:
            maxd = LIMITS["maxDevices"]
            if maxd and rate_online_count() > maxd and ip not in DEVICES:
                self.send_json({"ok": False, "err": f"在线设备数已达上限（{maxd} 台）"}, 429)
                return True
        reason = rate_check(ip)
        if reason:
            self.send_json({"ok": False, "err": reason}, 429)
            return True
        return False

    def is_banned(self):
        """管理员封禁的来源 IP 一律拒绝。
        本机（127.0.0.1 / ::1）永不受封禁影响 —— 否则管理员会把自己锁在门外。"""
        ip = self.client_address[0]
        if ip in ("127.0.0.1", "::1", "localhost"):
            return False
        with LOCK:
            banned = ip in ADMIN["banned"]
        if banned:
            self.send_json({"ok": False, "err": "已被管理员封禁"}, 403)
        return banned

    def path_after(self, prefix):
        raw = self.path[len(prefix):]
        return urllib.parse.unquote(raw.split("?")[0])

    def drain_body(self, max_bytes=10 * 1024 * 1024):
        """把未读的请求体读完丢弃，保持 keep-alive 连接同步。
        超过 max_bytes 的请求体不值得排空（返回 False，调用方应断开连接）"""
        try:
            remaining = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            # 长度非法（如 "abc"）时无法判定请求体边界，必须断开连接，
            # 否则残留字节会被当作下一个请求解析（HTTP 请求走私）
            return False
        if remaining < 0:
            return False
        if remaining > max_bytes:
            return False
        while remaining > 0:
            chunk = self.rfile.read(min(CHUNK, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
        return True

    # ---------- GET ----------
    def do_GET(self):
        self.track()
        if self.is_banned():
            return
        if self.rate_guard():
            return
        if self.reject_bad_host():
            return
        path = self.path.split("?")[0]
        # ---------- 管理员后台（独立鉴权，仅限局域网/本机） ----------
        if path == "/admin" or path == "/admin/" or path == "/admin.html":
            if not self.admin_guard():
                return
            return self.send_html(ADMIN_HTML)
        if path.startswith("/api/admin/"):
            return self.handle_admin_get(path)
        if path == "/" or path == "/index.html":
            # 链接带访问密钥 → 直接发会话 Cookie，后续请求免密
            if self.key_ok():
                return self.send_html(UI_HTML, cookie=self.new_session_cookie())
            return self.send_html(UI_HTML)   # 界面本身不设防，API 才需要凭据
        if path == "/api/session":
            return self.handle_session()
        if path == "/api/login":
            return self.send_json({"ok": False, "need": True})
        # 断点续传探测：属于上传流程，临时上传码也放行
        if path.startswith("/api/upload/probe/"):
            if not (self.authed() or self.upload_only_ok()):
                return self.send_json({"ok": False, "need": True}, 401)
            return self.handle_probe(self.path_after("/api/upload/probe/"))
        # ---- PWA 静态资源：必须在鉴权之前放行（2026-10-09 修复）----
        # 否则开着连接码时，未登录用户打开首页虽能看到界面，却拿不到 manifest / 图标 /
        # Service Worker：PWA 装不上、离线缓存失效。这些资源本身不含任何敏感信息。
        if path == "/manifest.webmanifest":
            body = json.dumps({
                "name": "飞传", "short_name": "飞传", "start_url": "./",
                "display": "standalone", "background_color": "#0f2b46", "theme_color": "#0f2b46",
                "icons": [{"src": "/icon.png", "sizes": "192x192", "type": "image/png"},
                          {"src": "/icon512.png", "sizes": "512x512", "type": "image/png"}],
            }, ensure_ascii=False).encode("utf-8")
            return self.send_bytes(body, "application/manifest+json; charset=utf-8",
                                   cache="max-age=3600")
        if path == "/icon.png" or path == "/icon512.png":
            size = 512 if path == "/icon512.png" else 192
            ic = _ICON_CACHE.get(size)
            if ic is None:
                ic = make_icon_png(size)
                _ICON_CACHE[size] = ic
            return self.send_bytes(ic, "image/png", cache="max-age=86400")
        if path == "/sw.js":
            # Service Worker 脚本本身绝不能被缓存，否则浏览器永远拿不到新版 SW
            return self.send_bytes(SW_JS.encode("utf-8"),
                                   "text/javascript; charset=utf-8",
                                   cache="no-cache, no-store, must-revalidate")
        if path == "/favicon.ico":
            ic = _ICON_CACHE.get(64)
            if ic is None:
                ic = _ICON_CACHE[64] = make_icon_png(64)
            return self.send_bytes(ic, "image/png")
        if self.require_auth():
            return
        if path == "/api/list":
            return self.handle_list()
        if path.startswith("/api/download/"):
            return self.handle_download(self.path_after("/api/download/"))
        if path == "/api/zip":
            return self.handle_zip()
        if path == "/api/messages":
            after = 0
            m = re.search(r"[?&]after=(\d+)", self.path)
            if m:
                after = int(m.group(1))
            ip = self.client_address[0]
            with LOCK:
                # after=0 时返回最近 80 条（打开即见最新历史）；否则返回之后最早的 80 条（分页不丢）
                pool = [m2 for m2 in MSGS if m2["id"] > after]
                if after == 0:
                    pool = pool[-80:]
                else:
                    pool = pool[:80]
                msgs = []
                for m2 in pool:
                    if m2.get("to") and m2["to"] not in ("all", ip) and m2["ip"] != ip:
                        continue   # 定向消息只发给目标设备（发送者自己可见）
                    msgs.append(dict(m2, self=(m2["ip"] == ip)))
            return self.send_json({"msgs": msgs})
        if path == "/api/history":
            # 快照在锁内取、响应在锁外发：慢客户端（只请求不读响应）会让 wfile.write 阻塞，
            # 若此刻仍持锁，全服务的请求线程都会被一起卡住
            with LOCK:
                snap = list(HISTORY["transfers"][-120:])
            return self.send_json({"transfers": snap})
        if path == "/api/settings":
            with LOCK:
                snap = dict(SETTINGS)
            return self.send_json({"settings": snap})
        if path == "/api/ticket":
            with LOCK:
                on = bool(UPLOAD_TICKET["token"] and UPLOAD_TICKET["expire"] > time.time())
                left = max(0, int(UPLOAD_TICKET["expire"] - time.time())) if on else 0
                ups = UPLOAD_TICKET.get("uploads", 0)
            return self.send_json({"on": on, "left": left, "uploads": ups})
        if path == "/api/frp":
            st = frp_state()
            return self.send_json({
                "installed": frp_installed(),
                "running": st["running"],
                "version": FRP_VERSION,
                "remoteHost": st["remoteHost"],
                "remotePort": st["remotePort"],
                "uptime": int(time.time() - st["startedAt"]) if st["running"] else 0,
                "log": frp_tail(),
            })
        if path == "/api/devices":
            return self.handle_devices()
        if path == "/api/ping":
            return self.send_json({"ok": True})
        self.send_json({"ok": False, "err": "not found"}, 404)

    def local_only(self):
        """请求是否来自本机（用于只应暴露给电脑端自身的信息，如访问密钥）"""
        ip = self.client_address[0]
        return ip in ("127.0.0.1", "::1", "localhost")

    # ================= 管理员后台：鉴权与接口 =================
    def admin_guard(self):
        """管理员入口统一守卫：仅限本机 / 局域网来源。
        即使开着 frp 穿透，公网也无法通过**穿透域名**访问管理后台。

        ⚠ 2026-10-09 说明：本函数判的是「来源是否属于本机/内网」（可达性），
        与「API 是否免密钥」（is_lan_source）不是一回事 —— 穿透流量经 frpc 转发后
        源 IP 也是 127.0.0.1，两者在连接层无法区分。所以这里刻意放宽到
        「回环 或 内网来源」，好处是本机不会被自己挡在后台之外；真正的防线交给
        管理员密码（PBKDF2 20 万轮）+ 登录失败限流。用**已登记的穿透域名**访问后台
        仍一律 403（公网入口保持不可见）。"""
        src = self.client_address[0]
        host = hostname_of(self.headers.get("Host"))
        with LOCK:
            extra = set(EXTRA_HOSTS)
        if (host and host in extra) or not is_lan_ip(src):
            self.send_json({"ok": False, "err": "管理后台仅限局域网/本机访问", "needAdmin": True}, 403)
            return False
        return True

    def admin_need_login(self):
        self.send_json({"ok": False, "err": "需要管理员登录", "needAdmin": True}, 401)

    def handle_admin_get(self, path):
        if not self.admin_guard():
            return
        sub = path[len("/api/admin"):]
        if sub == "/ping":
            ok = admin_session_ok(self)
            return self.send_json({"ok": ok}, 200 if ok else 401)
        if sub == "/login":
            return self.send_json({"ok": False, "needAdmin": True}, 401)
        if not admin_session_ok(self):
            return self.admin_need_login()
        if sub == "/overview":
            return self.admin_overview()
        if sub == "/files":
            return self.admin_files()
        if sub == "/messages":
            with LOCK:
                msgs = [dict(m) for m in MSGS[-300:]]
            return self.send_json({"msgs": msgs})
        if sub == "/logs":
            with LOCK:
                logs = list(HISTORY["transfers"][-300:])
            return self.send_json({"logs": logs})
        if sub == "/devices":
            return self.handle_devices()
        if sub == "/pins":
            return self.admin_pins()
        if sub == "/rate":
            return self.send_json(rate_status())
        if sub == "/frp":
            return self.send_json({"log": frp_tail(30)})
        return self.not_found()

    def admin_overview(self):
        files, total = [], 0
        for _fp, rel in share_walk():
            try:
                st = os.stat(_fp)
            except OSError:
                continue
            files.append(rel)
            total += st.st_size
        try:
            free = shutil.disk_usage(SHARE).free
        except OSError:
            free = 0
        now = time.time()
        with LOCK:
            devs = [ip for ip, d in DEVICES.items() if now - d.get("last", 0) < 300]
            msg_count, hist_count = len(MSGS), len(HISTORY["transfers"])
            hosts = sorted(EXTRA_HOSTS)
            admin_sess = len(admin_sessions)
            banned = sorted(ADMIN["banned"])
        st = frp_state()
        return self.send_json({
            "name": PC_NAME,
            "port": PORT,
            "uptime": int(now - START_TS),
            "fileCount": len(files),
            "fileBytes": total,
            "freeGB": round(free / 1024 ** 3, 1),
            "deviceCount": len(devs),
            "msgCount": msg_count,
            "histCount": hist_count,
            "hosts": hosts,
            "banned": banned,
            "adminUser": ADMIN["user"],
            "lastLogin": ADMIN["lastLogin"],
            "adminSessions": admin_sess,
            "autocleanDays": SETTINGS.get("autocleanDays", 0),
            "pinTtlMax": RANDOM_PIN_TTL,
            "frp": {
                "running": st["running"],
                "version": FRP_VERSION,
                "remoteHost": st["remoteHost"],
                "remotePort": st["remotePort"],
            },
        })

    def admin_files(self):
        files, total = [], 0
        for fp, rel in share_walk():
            try:
                st = os.stat(fp)
            except OSError:
                continue
            files.append({"name": rel, "size": st.st_size, "mtime": int(st.st_mtime)})
            total += st.st_size
        files.sort(key=lambda x: -x["mtime"])
        return self.send_json({"files": files, "total": total})

    def admin_pins(self):
        snap = pin_snapshot()
        out = []
        with LOCK:
            rand = dict(RANDOM_PINS)
        for c in snap["codes"]:
            custom = c not in rand
            out.append({"code": c, "custom": custom,
                        "left": None if custom else pin_remaining(c)})
        return self.send_json({"list": out, "ttlMax": RANDOM_PIN_TTL})

    def admin_json(self, body):
        """管理员 POST 统一解析（返回 (data, 已响应)）"""
        data = self.parse_json_body(body)
        if data is None:
            self.send_json({"ok": False, "err": "参数错误"}, 400)
            return None, True
        return data, False

    def handle_admin_post(self, path, body):
        if not self.admin_guard():
            return
        sub = path[len("/api/admin"):]

        # ---- 登录（无需已有会话） ----
        if sub == "/login":
            data, done = self.admin_json(body)
            if done:
                return
            ip = self.client_address[0]
            locked = admin_login_guard(ip)
            if locked:
                return self.send_json({"ok": False,
                                       "err": f"失败次数过多，请 {locked // 60 + 1} 分钟后再试"}, 429)
            if admin_check_password(str(data.get("password", ""))):
                admin_login_ok(ip)
                log_event("🔐 管理员登录成功")
                return self.send_json({"ok": True}, cookie=admin_new_session())
            admin_login_fail(ip)
            log_event(f"⚠ 管理员登录失败（来自 {ip}）")
            return self.send_json({"ok": False, "err": "密码不对"}, 403)

        # ---- 以下均需管理员会话 ----
        if not admin_session_ok(self):
            return self.admin_need_login()

        if sub == "/logout":
            tok = parse_cookies(self).get("ft_admin", "")
            with LOCK:
                admin_sessions.pop(tok, None)
            return self.send_json({"ok": True})

        if sub == "/files/remove":
            data, done = self.admin_json(body)
            if done:
                return
            parts = safe_rel_path(str(data.get("name", "")))
            if not parts:
                return self.send_json({"ok": False, "err": "路径非法"}, 400)
            fp = os.path.join(SHARE, *parts)
            if not os.path.isfile(fp):
                return self.send_json({"ok": False, "err": "文件不存在"}, 404)
            try:
                os.remove(fp)
            except OSError as e:
                return self.send_json({"ok": False, "err": f"删除失败：{e}"}, 500)
            log_event(f"🗑 管理员删除 {('/'.join(parts))}")
            return self.send_json({"ok": True})

        if sub == "/files/rename":
            data, done = self.admin_json(body)
            if done:
                return
            src = safe_rel_path(str(data.get("from", "")))
            dst = safe_rel_path(str(data.get("to", "")))
            if not src or not dst:
                return self.send_json({"ok": False, "err": "路径非法"}, 400)
            fp_src, fp_dst = os.path.join(SHARE, *src), os.path.join(SHARE, *dst)
            if not os.path.isfile(fp_src):
                return self.send_json({"ok": False, "err": "源文件不存在"}, 404)
            if os.path.exists(fp_dst):
                return self.send_json({"ok": False, "err": "目标名已存在"}, 409)
            try:
                os.makedirs(os.path.dirname(fp_dst), exist_ok=True)
                os.replace(fp_src, fp_dst)
            except OSError as e:
                return self.send_json({"ok": False, "err": f"重命名失败：{e}"}, 500)
            log_event(f"✏ 管理员重命名 {('/'.join(src))} → {('/'.join(dst))}")
            return self.send_json({"ok": True})

        if sub == "/files/clear":
            removed = 0
            for fp, _rel in list(share_walk()):
                try:
                    os.remove(fp)
                    removed += 1
                except OSError:
                    pass
            # 清掉空目录
            for root2, dirs2, _f in os.walk(SHARE, topdown=False):
                if os.path.abspath(root2) == os.path.abspath(SHARE):
                    continue
                try:
                    os.rmdir(root2)
                except OSError:
                    pass
            log_event(f"🧹 管理员清空共享目录（{removed} 个文件）")
            return self.send_json({"ok": True, "removed": removed})

        if sub == "/messages/clear":
            with LOCK:
                n = len(MSGS)
                MSGS.clear()
            save_history()
            log_event(f"🧹 管理员清空消息记录（{n} 条）")
            return self.send_json({"ok": True, "removed": n})

        if sub == "/logs/clear":
            with LOCK:
                n = len(HISTORY["transfers"])
                HISTORY["transfers"].clear()
            save_history()
            return self.send_json({"ok": True, "removed": n})

        if sub == "/broadcast":
            data, done = self.admin_json(body)
            if done:
                return
            text = str(data.get("text", "")).strip()[:4000]
            if not text:
                return self.send_json({"ok": False, "err": "内容为空"}, 400)
            push_msg(None, text, sys=True)
            return self.send_json({"ok": True})

        if sub == "/rate/limits":
            data, done = self.admin_json(body)
            if done:
                return
            out = rate_set(data.get("limits") or {})
            log_event("🛡 管理员调整了接入限流阈值")
            return self.send_json({"ok": True, "limits": out})

        if sub == "/rate/reset":
            rate_reset()
            log_event("🛡 管理员清空了限流记录（解除所有锁定）")
            return self.send_json({"ok": True})

        if sub == "/kick":
            with LOCK:
                n = len(sessions)
                sessions.clear()
            log_event(f"🔒 管理员踢出全部设备会话（{n} 个）")
            return self.send_json({"ok": True, "kicked": n})

        if sub == "/ban":
            data, done = self.admin_json(body)
            if done:
                return
            ip = str(data.get("ip", "")).strip()[:64]
            if not ip:
                return self.send_json({"ok": False, "err": "IP 为空"}, 400)
            with LOCK:
                if ip not in ADMIN["banned"]:
                    ADMIN["banned"].append(ip)
                DEVICES.pop(ip, None)
            save_admin()
            log_event(f"🚫 管理员封禁 {ip}")
            return self.send_json({"ok": True})

        if sub == "/unban":
            data, done = self.admin_json(body)
            if done:
                return
            ip = str(data.get("ip", "")).strip()[:64]
            with LOCK:
                if ip in ADMIN["banned"]:
                    ADMIN["banned"].remove(ip)
            save_admin()
            return self.send_json({"ok": True})

        if sub == "/pins/add":
            data, done = self.admin_json(body)
            if done:
                return
            code = str(data.get("code", "")).strip()
            if not code:
                code = f"{secrets.randbelow(9000) + 1000}"   # 留空 → 随机
            if not re.fullmatch(r"\d{4,12}", code):
                return self.send_json({"ok": False, "err": "连接码须为 4-12 位数字"}, 400)
            is_random = str(data.get("random", "")) == "1"
            with LOCK:
                dup = code in PINS
                if not dup:
                    PINS.append(code)
                    if is_random:
                        RANDOM_PINS[code] = time.time()
                    n_pins = len(PINS)
            if dup:
                # 响应一律放到锁外（锁内写 socket 会被慢客户端拖住整个服务）
                return self.send_json({"ok": False, "err": "该连接码已存在"}, 409)
            log_event(f"🔑 管理员添加连接码（共 {n_pins} 个）")   # 不记录具体码值
            return self.send_json({"ok": True, "code": code})

        if sub == "/pins/remove":
            data, done = self.admin_json(body)
            if done:
                return
            code = str(data.get("code", "")).strip()
            with LOCK:
                missing = code not in PINS
                if not missing:
                    PINS.remove(code)
                    RANDOM_PINS.pop(code, None)
                    sessions.clear()
            if missing:
                return self.send_json({"ok": False, "err": "连接码不存在"}, 404)
            log_event("🔑 管理员删除了一个连接码")
            return self.send_json({"ok": True})

        if sub == "/pins/roll":
            with LOCK:
                for c in [c for c in PINS if c in RANDOM_PINS]:
                    PINS.remove(c)
                RANDOM_PINS.clear()
                code = f"{secrets.randbelow(9000) + 1000}"
                while code in PINS:
                    code = f"{secrets.randbelow(9000) + 1000}"
                PINS.append(code)
                RANDOM_PINS[code] = time.time()
                sessions.clear()
            log_event("🔄 管理员更换了随机连接码")
            return self.send_json({"ok": True, "code": code})

        if sub == "/pins/ttl":
            data, done = self.admin_json(body)
            if done:
                return
            try:
                ttl = int(data.get("ttl"))
            except (TypeError, ValueError):
                return self.send_json({"ok": False, "err": "参数错误"}, 400)
            if ttl != 0 and not (60 <= ttl <= 7 * 86400):
                return self.send_json({"ok": False, "err": "有效期需在 1 分钟 ~ 7 天之间"}, 400)
            global RANDOM_PIN_TTL
            RANDOM_PIN_TTL = ttl
            save_settings()
            log_event(f"⏱ 管理员设置随机码有效期：{ttl_text()}")
            return self.send_json({"ok": True, "ttl": ttl})

        if sub == "/settings":
            data, done = self.admin_json(body)
            if done:
                return
            days = data.get("autocleanDays")
            if isinstance(days, int) and not isinstance(days, bool) and days in (0, 1, 3, 7, 30):
                with LOCK:
                    SETTINGS["autocleanDays"] = days
                save_settings()
                log_event(f"🧹 管理员设置自动清理为 {days if days else '关闭'}")
            ah = data.get("allowedHost")
            if isinstance(ah, str) and ah.strip():
                h = ah.strip().lower()
                if not host_valid(h):
                    return self.send_json({"ok": False, "err": "域名格式不合法"}, 400)
                with LOCK:
                    EXTRA_HOSTS.add(h)
                save_settings()
                log_event(f"🌐 管理员信任域名：{h}")
            with LOCK:
                hosts = sorted(EXTRA_HOSTS)
            return self.send_json({"ok": True, "hosts": hosts})

        if sub == "/frp/start":
            with LOCK:
                cfgs = ADMIN.get("frpCfg") or {}
            if not cfgs:
                return self.send_json({"ok": False, "err": "尚未配置穿透参数，请在电脑端 GUI 或网页启动一次"}, 400)
            ok, msg = frp_start(cfgs.get("server", ""), cfgs.get("port", 7000),
                                cfgs.get("token", ""), cfgs.get("remotePort", 0),
                                user=cfgs.get("user", ""), proxy_name=cfgs.get("proxyName", ""))
            if ok:
                with LOCK:
                    EXTRA_HOSTS.add(str(cfgs.get("server", "")).lower())
                save_settings()
            return self.send_json({"ok": ok, "msg": msg, "log": frp_tail()})

        if sub == "/frp/stop":
            ok, msg = frp_stop()
            return self.send_json({"ok": ok, "msg": msg})

        if sub == "/password":
            data, done = self.admin_json(body)
            if done:
                return
            old = str(data.get("old", ""))
            new = str(data.get("new", ""))
            if not admin_check_password(old):
                return self.send_json({"ok": False, "err": "当前密码不对"}, 403)
            if len(new) < 6:
                return self.send_json({"ok": False, "err": "新密码至少 6 位"}, 400)
            admin_set_password(new)
            n = admin_kick_all()
            log_event(f"🔐 管理员密码已修改（踢出 {n} 个管理会话）")
            return self.send_json({"ok": True})

        if sub == "/unban-all":
            with LOCK:
                ADMIN["banned"].clear()
            save_admin()
            return self.send_json({"ok": True})

        return self.not_found()

    def handle_login(self, body):
        """校验连接码并发会话 Cookie。
        多个连接码并存（自定义 + 随机），任意一个匹配即可。
        接入限流在此处计数：失败累计会锁定该 IP，成功也会计入配额。"""
        ip = self.client_address[0]
        # 先查限流（失败过多 / 频次超限 → 直接拒，避免继续爆破）
        reason = rate_check(ip)
        if reason:
            log_event(f"⛔ 接入被限流拒绝（{ip}）：{reason}")
            return self.send_json({"ok": False, "err": reason}, 429)
        pin_purge_expired()          # 先把过期的随机码清掉
        with LOCK:
            pins_now = list(PINS)
        if not pins_now:
            rate_success(ip)
            return self.send_json({"ok": True}, cookie=self.new_session_cookie())
        data = self.parse_json_body(body)
        if data is None:
            return self.send_json({"ok": False, "err": "参数错误"}, 400)
        pin = str(data.get("pin", ""))
        # 任意一个码匹配即可；用常量时间比较防时序侧信道。
        # 2026-10-09 修复：compare_digest 对含非 ASCII 的 str 抛 TypeError ——
        # 未认证者发一个 {"pin":"中"} 就能打断连接并刷一屏堆栈。先判 isascii，
        # 非 ASCII 直接判不匹配（连接码本来就只可能是数字）。
        hit = bool(pin) and pin.isascii() and any(secrets.compare_digest(pin, str(p)) for p in pins_now)
        if not hit:
            rate_fail(ip)
            with LOCK:
                left = LIMITS["failPerIp"] - RATE["ipFails"].get(ip, [0])[0]
            tip = f"，还可尝试 {left} 次" if 0 < left <= 3 else ""
            log_event(f"⚠ 连接码验证失败（来自 {ip}）{tip}")
            return self.send_json({"ok": False, "err": "连接码不对" + tip}, 403)
        rate_success(ip)
        print("  🔓 新设备已连接（连接码验证通过）")
        log_event("🔓 新设备通过连接码验证")   # 不记录用的是哪个码（避免日志泄露）
        return self.send_json({"ok": True}, cookie=self.new_session_cookie())

    def handle_session(self):
        total, used, free = shutil.disk_usage(SHARE)
        urls = [f"http://{ip}:{PORT}" for ip in lan_ips()]
        host = self.headers.get("Host", "")
        here = f"http://{host}" if host else (urls[0] if urls else f"http://127.0.0.1:{PORT}")
        with LOCK:
            hosts = sorted(EXTRA_HOSTS)
        # 安全：访问密钥等同万能凭据（key_ok() 可绕过连接码）。
        # 只下发给「本机 / 局域网」来源；公网（含经穿透域名进来的流量，
        # 其源 IP 是 127.0.0.1）一律不下发，必须走连接码或电脑端生成的 ?key= 链接。
        lan_src = self.is_lan_source()
        ticket_ok = self.upload_ticket_ok()
        full = self.authed()
        with LOCK:
            tk_on = bool(UPLOAD_TICKET["token"] and UPLOAD_TICKET["expire"] > time.time())
            tk_left = max(0, int(UPLOAD_TICKET["expire"] - time.time())) if tk_on else 0
            tk_uploads = UPLOAD_TICKET.get("uploads", 0) if tk_on else 0
        key = ACCESS_KEY if lan_src else ""
        base = next((u for u in urls if "127.0.0.1" not in u),
                    urls[0] if urls else f"http://127.0.0.1:{PORT}")
        share = f"{base}/?key={ACCESS_KEY}" if lan_src else ""
        pi = pin_snapshot()
        return self.send_json({
            # 拿着有效临时上传码的人也让他进界面（否则他会卡在连接码登录框上），
            # 但服务端只放行上传接口 —— 前端据 uploadOnly 显示提示并藏掉其它操作
            "auth": full or ticket_ok,
            "lanFree": lan_src,
            "uploadOnly": bool(ticket_ok and not full),
            "name": PC_NAME,
            "freeGB": round(free / 1024 ** 3, 1),
            "pinOn": pi["on"],
            "pinLen": pi["min_len"],
            "pinMax": pi["max_len"],
            "pinCount": pi["count"],
            "pinTtl": pi["ttl"],
            "pinTtlMax": RANDOM_PIN_TTL,
            "urls": urls,
            "here": here,
            "hosts": hosts,
            "publicWarn": bool(hosts) and not pi["on"],
            "key": key,
            "shareUrl": share,
            "ticketOn": tk_on,
            "ticketLeft": tk_left,
            "ticketUploads": tk_uploads,
        })

    def handle_list(self):
        items = []
        for root2, dirs2, files2 in os.walk(SHARE):
            for f in files2:
                fp = os.path.join(root2, f)
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                rel = os.path.relpath(fp, SHARE).replace("\\", "/")
                items.append({"name": rel, "size": st.st_size, "mtime": int(st.st_mtime)})
        items.sort(key=lambda x: -x["mtime"])
        return self.send_json({"files": items})

    def handle_devices(self):
        now = time.time()
        out = []
        with LOCK:
            names = dict(DEVICE_NAMES)
        for ip, d in DEVICES.items():
            if now - d["last"] < 300:
                out.append({"ip": ip, "plat": ua_plat(d["ua"]),
                            "name": names.get(ip, ""), "last": int(d["last"])})
        out.sort(key=lambda x: -x["last"])
        return self.send_json({"devices": out})

    def handle_download(self, name, attach=True):
        parts = safe_rel_path(name)
        if not parts:
            return self.send_json({"ok": False, "err": "路径非法"}, 400)
        name = "/".join(parts)
        fp = os.path.join(SHARE, *parts)
        if not os.path.isfile(fp):
            return self.send_json({"ok": False, "err": "文件不存在"}, 404)
        ctype = guess_ctype(name)
        dl = "dl=1" in self.path
        headers = [("Accept-Ranges", "bytes"),
                   ("X-Content-Type-Options", "nosniff")]
        if dl:
            qname = urllib.parse.quote(name)
            headers.append(("Content-Disposition", f"attachment; filename*=UTF-8''{qname}"))
        else:
            headers.append(("Content-Disposition", "inline"))
            # 用户上传的可执行内容内联打开时禁止其执行脚本（防存储型 XSS）：
            # html/svg/xml 会解析脚本，js 直接打开即被当作脚本执行
            if name.lower().endswith((".html", ".htm", ".svg", ".xml", ".js", ".mjs", ".xhtml")):
                headers.append(("Content-Security-Policy", "sandbox"))
        rng = self.headers.get("Range")
        # 先持有文件句柄再发送响应头：否则取 size 与 open 之间文件被删/清理，
        # 头已发出（含 Content-Length）却读不到内容，客户端会挂起到超时
        try:
            f = open(fp, "rb")
        except OSError:
            return self.send_json({"ok": False, "err": "文件不存在"}, 404)
        with f:
            try:
                size = os.fstat(f.fileno()).st_size   # 从已持有的句柄取，杜绝竞态
            except OSError:
                size = 0
            if size <= 0:
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", "0")
                for k, v in headers:
                    self.send_header(k, v)
                self.end_headers()
                return
            if rng:
                parsed = parse_byte_range(rng, size)
                if parsed == "unsatisfiable":
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if parsed:
                    start, end = parsed
                    self.send_response(206)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.send_header("Content-Length", str(end - start + 1))
                    for k, v in headers:
                        self.send_header(k, v)
                    self.end_headers()
                    try:
                        f.seek(start)
                        remain = end - start + 1
                        while remain > 0:
                            chunk = f.read(min(CHUNK, remain))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            remain -= len(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        pass   # 客户端提前断开，正常情况
                    return
                # Range 语法不被支持（含多段）：按 RFC 7233 忽略并回完整内容
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            if not rng:
                log_event(f"⬇ 下载 {name} → {self.client_address[0]}")
            try:
                while True:
                    chunk = f.read(CHUNK)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass   # 客户端提前断开，正常情况

    def handle_zip(self):
        # 递归收集（与 handle_list 的 os.walk 行为保持一致），
        # 否则「文件夹整包上传」的内容在列表里可见、打包却全部缺失
        files = []
        for root2, dirs2, files2 in os.walk(SHARE):
            for f in files2:
                fp = os.path.join(root2, f)
                rel = os.path.relpath(fp, SHARE).replace("\\", "/")
                files.append((fp, rel))
        if not files:
            return self.send_json({"ok": False, "err": "没有文件可打包"}, 400)
        tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        tmp.close()
        try:
            with zipfile.ZipFile(tmp.name, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
                for fp, rel in files:
                    if os.path.isfile(fp):   # 打包期间可能被删除，跳过
                        z.write(fp, rel)
            size = os.path.getsize(tmp.name)
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(size))
            qname = urllib.parse.quote(f"{PC_NAME}-共享文件.zip")
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{qname}")
            self.end_headers()
            with open(tmp.name, "rb") as f:
                while True:
                    chunk = f.read(CHUNK)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        finally:
            threading.Timer(5, lambda: os.path.exists(tmp.name) and os.remove(tmp.name)).start()

    def handle_probe(self, rel):
        """上传前的断点探测。

        2026-10-09：额外返回 mtime —— 前端据此判断「服务器上这个半截文件是不是我刚刚
        中断留下的」。否则会把共享目录里**同名但内容不同的另一个文件**当成自己的半成品
        继续写，两个文件被静默拼接成一个损坏文件。"""
        parts = safe_rel_path(rel)
        if not parts:
            return self.send_json({"exists": False, "size": 0, "mtime": 0})
        fp = os.path.join(SHARE, *parts)
        exists = os.path.isfile(fp)
        return self.send_json({"exists": exists,
                               "size": os.path.getsize(fp) if exists else 0,
                               "mtime": int(os.path.getmtime(fp)) if exists else 0})

    # ---------- PUT（上传，支持子目录与断点续传） ----------
    @staticmethod
    def _open_for_resume(fp, offset):
        """续传：打开已有文件、取得**独占锁**、定位到 offset（截断其后多余部分）。
        返回 (句柄, 错误)；错误为 None 时句柄可用。

        2026-10-09 修复：此前「检查文件大小 → 打开并 seek」不是原子的，
        两个客户端同时续传同一文件时两边检查都通过，随后各自 seek(offset) 交错写入，
        最终文件内容错乱而两端都收到 200。这里用文件区域锁把整个续传写过程串行化
        （Windows 用 msvcrt，其它平台用 fcntl；句柄关闭即自动释放）。
        拿不到锁说明另一个续传正在进行 —— 返回 409 让客户端稍后重试。"""
        try:
            fh = open(fp, "r+b")
        except OSError as e:
            return None, (f"打开续传文件失败：{e}", 500)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                fh.close()
            except OSError:
                pass
            return None, ("该文件正在被另一个上传续写，请稍后重试", 409)
        try:
            fh.seek(offset)
            fh.truncate()     # 截断到当前位置，保证后续从 offset 续写
        except OSError as e:
            try:
                fh.close()
            except OSError:
                pass
            return None, (f"续传定位失败：{e}", 500)
        return fh, None

    @staticmethod
    def _create_unique(fp, name, need_mkdir):
        """新建文件：O_CREAT|O_EXCL 原子占位，重名自动加 (1)(2)…
        返回 (句柄, 最终路径, 错误)。"""
        if need_mkdir:
            try:
                os.makedirs(os.path.dirname(fp), exist_ok=True)
            except OSError as e:
                return None, fp, (f"创建目录失败：{e}", 500)
        base, ext = os.path.splitext(name)
        d = os.path.dirname(fp) or SHARE
        for n in range(0, 1000):
            cand = fp if n == 0 else os.path.join(d, f"{base} ({n}){ext}")
            try:
                fd = os.open(cand, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                             | getattr(os, "O_BINARY", 0), 0o644)
                return os.fdopen(fd, "wb"), cand, None
            except FileExistsError:
                continue
            except OSError as e:
                return None, fp, (f"写入失败：{e}", 500)
        return None, fp, ("同名文件过多（已超过 999 个）", 409)

    def do_PUT(self):
        self.track()
        if self.is_banned():
            return
        if self.rate_guard():
            return
        if self.reject_bad_host():
            return
        # 临时上传码（限时、只允许上传）：必须在 require_auth 之前判断 ——
        # require_auth 一旦不通过就直接回 401，轮不到下面放行
        if not self.upload_only_ok():
            # 未认证时必须先排空请求体，否则 keep-alive 连接的残留字节会污染下一个请求
            if self.require_auth(drain=True):
                return
        if not self.path.startswith("/api/upload/"):
            return self.not_found()
        parts = safe_rel_path(self.path_after("/api/upload/"))
        if not parts:
            return self.send_json({"ok": False, "err": "文件名非法"}, 400)
        name = parts[-1]
        try:
            offset = int(self.headers.get("Upload-Offset") or 0)
        except ValueError:
            offset = 0
        offset = max(0, offset)
        fp = os.path.join(SHARE, *parts)
        if offset > 0:
            # 断点续传：文件必须已存在且当前大小与偏移一致
            if not os.path.isfile(fp):
                return self.send_json({"ok": False, "err": "续传目标不存在"}, 404)
            if os.path.getsize(fp) != offset:
                return self.send_json({"ok": False, "err": "偏移不匹配，请重新上传"}, 409)
        size = int(self.headers.get("Content-Length") or 0)
        # 磁盘空间预检（预留 64MB 余量）；本次要新增的字节数就是 size 本身。
        # 请求体未读，需断开连接
        try:
            if size > shutil.disk_usage(SHARE).free - KEEP_FREE:
                self.close_connection = True
                return self.send_json({"ok": False, "err": "电脑磁盘空间不足"}, 507)
        except OSError:
            pass
        # 原子占位：O_CREAT|O_EXCL 保证并发同名上传各自拿到不同文件，
        # 避免 check-then-act 竞态导致后写覆盖先写（两端都报成功但丢数据）
        if offset > 0:
            fh, err = self._open_for_resume(fp, offset)
        else:
            fh, fp, err = self._create_unique(fp, name, len(parts) > 1)
        if err:
            return self.send_json({"ok": False, "err": err[0]}, err[1])
        # Content-Length 是【本次请求体的字节数】，不是文件总大小。
        # 续传时文件最终大小 = offset + size，所以要写入的正是 size 本身。
        # （曾经误写成 size - offset，导致续传时 remain 为负、一个字节都写不进去）
        body_len = size
        try:
            remain = body_len
            while remain > 0:
                chunk = self.rfile.read(min(CHUNK, remain))
                if not chunk:
                    break
                fh.write(chunk)
                remain -= len(chunk)
        except OSError as e:
            try:
                fh.close()
            except OSError:
                pass
            if offset == 0:
                try:
                    os.remove(fp)
                except OSError:
                    pass
            return self.send_json({"ok": False, "err": f"写入失败：{e}"}, 500)
        finally:
            # 2026-10-09 修复：此前 close() 的异常被静默吞掉 —— 磁盘写满时，最后不足一个
            # 缓冲区的数据停在 BufferedWriter 里，flush 失败也照样返回 ok:true（静默截断）。
            # 现在显式 flush + fsync，失败按「写入磁盘失败」处理。
            flush_err = None
            try:
                fh.flush()
                os.fsync(fh.fileno())
            except OSError as e:
                flush_err = e
            try:
                fh.close()
            except OSError as e:
                flush_err = flush_err or e
        if flush_err is not None:
            if offset == 0:
                try:
                    os.remove(fp)
                except OSError:
                    pass
            return self.send_json({"ok": False, "err": f"写入磁盘失败：{flush_err}"}, 500)
        if remain > 0:
            # 客户端提前断开：保留已传部分供续传，但本次报中断
            return self.send_json({"ok": False, "err": "传输中断，可点击续传", "partial": True,
                                   "received": offset + (body_len - remain)}, 400)
        final_name = os.path.relpath(fp, SHARE).replace("\\", "/")
        total_size = offset + body_len
        # 落盘尺寸校验：尺寸吻合才报成功（挡住缓冲区/文件系统层面的静默截断）
        try:
            on_disk = os.path.getsize(fp)
        except OSError:
            on_disk = -1
        if on_disk != total_size:
            return self.send_json({"ok": False, "err": f"落盘尺寸不符（期望 {total_size}，实际 {on_disk}）"}, 500)
        print(f"  ✅ 收到文件：{final_name}（{body_len / 1024:.0f} KB，来自 {self.client_address[0]}）")
        if self.upload_ticket_ok():
            # 统计"通过临时上传码"收到的文件数（GUI 显示，结束时汇总进日志）
            with LOCK:
                UPLOAD_TICKET["uploads"] = UPLOAD_TICKET.get("uploads", 0) + 1
                UPLOAD_TICKET["used"] = int(time.time())
        push_msg(self, f"发送了文件「{final_name}」", sys=True)
        log_event(f"⬆ 收到 {final_name} ← {self.client_address[0]}", alert=(self.client_address[0] != "127.0.0.1"))
        return self.send_json({"ok": True, "name": final_name, "size": total_size})

    # ---------- POST ----------
    def do_POST(self):
        self.track()
        if self.is_banned():
            return
        if self.rate_guard():
            return
        if self.reject_bad_host():
            return
        path = self.path.split("?")[0]
        # POST 体都是小 JSON，限 1MB：未认证接口若接受任意 Content-Length，
        # 一个 "Content-Length: 5000000000" 就足以让 rfile.read() 撑爆内存
        MAX_BODY = 1024 * 1024
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.close_connection = True
            return self.send_json({"ok": False, "err": "Content-Length 非法"}, 400)
        if length > MAX_BODY:
            self.close_connection = True
            return self.send_json({"ok": False, "err": "请求体过大"}, 413)
        if length < 0:
            self.close_connection = True
            return self.send_json({"ok": False, "err": "Content-Length 非法"}, 400)
        body = self.rfile.read(length) if length else b"{}"
        if path.startswith("/api/admin/"):
            return self.handle_admin_post(path, body)
        if path == "/api/login":
            return self.handle_login(body)
        if self.require_auth():
            return
        if path == "/api/messages":
            data = self.parse_json_body(body)
            if data is None:
                return self.send_json({"ok": False, "err": "参数错误"}, 400)
            text = str(data.get("text", "")).strip()[:4000]
            to = str(data.get("to", "all") or "all")[:40]
            if to != "all" and not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", to):
                return self.send_json({"ok": False, "err": "目标设备非法"}, 400)
            if text:
                push_msg(self, text, to=to)
                log_event(f"💬 {text[:40]}" + (f" → {to}" if to != "all" else ""),
                          alert=(self.client_address[0] != "127.0.0.1"))
            return self.send_json({"ok": True})
        if path == "/api/settings":
            data = self.parse_json_body(body)
            if data is None:
                return self.send_json({"ok": False, "err": "参数错误"}, 400)
            days = data.get("autocleanDays")
            if isinstance(days, int) and not isinstance(days, bool) and days in (0, 1, 3, 7, 30):
                with LOCK:
                    SETTINGS["autocleanDays"] = days
                save_settings()
                log_event(f"🧹 自动清理设置为 {days if days else '关闭'}")
            ah = data.get("allowedHost")
            if isinstance(ah, str) and ah.strip():
                h = ah.strip().lower()
                # 与 frp_valid_server 同口径校验：只接受域名/IP 字符，
                # 否则可塞入任意字符串污染 Host 白名单（为 DNS rebinding 铺路）
                if not re.fullmatch(r"[a-z0-9]([a-z0-9.\-]{0,251}[a-z0-9])?", h):
                    return self.send_json({"ok": False, "err": "域名格式不合法（只允许字母数字点横线）"}, 400)
                if h not in EXTRA_HOSTS:
                    EXTRA_HOSTS.add(h)
                    save_settings()
                    log_event(f"🌐 已信任访问域名：{h}")
            return self.send_json({"ok": True, "settings": dict(SETTINGS),
                                   "hosts": sorted(EXTRA_HOSTS)})
        if path == "/api/frp/download":
            ok, msg = frp_download()
            return self.send_json({"ok": ok, "msg": msg})
        if path == "/api/frp/start":
            data = self.parse_json_body(body)
            if data is None:
                return self.send_json({"ok": False, "msg": "参数错误"}, 400)
            try:
                server = str(data.get("server", "")).strip()
                port = int(data.get("port") or 7000)
                token = str(data.get("token", "")).strip()
                user = str(data.get("user", "")).strip()
                proxy_name = str(data.get("proxyName", "")).strip()
                remote_port = int(data.get("remotePort") or 0)
            except (TypeError, ValueError):
                return self.send_json({"ok": False, "msg": "参数错误"}, 400)
            # 详细校验交由 frp_start（含 TOML 注入防护、端口范围与冲突检查）
            ok, msg = frp_start(server, port, token, remote_port,
                                user=user, proxy_name=proxy_name)
            if ok:
                # 仅在穿透真正启动后，才把服务器地址加入 Host 白名单
                with LOCK:
                    EXTRA_HOSTS.add(server.lower())
                save_settings()
            return self.send_json({"ok": ok, "msg": msg, "log": frp_tail()})
        if path == "/api/frp/stop":
            ok, msg = frp_stop()
            return self.send_json({"ok": ok, "msg": msg})
        if path == "/api/ticket":
            # 生成/续期临时上传码（只有已认证的人能调 —— 本函数在 require_auth 之后）
            data = self.parse_json_body(body) or {}
            try:
                mins = int(data.get("minutes") or TICKET_DEFAULT_MIN)
            except (TypeError, ValueError):
                mins = TICKET_DEFAULT_MIN
            mins = max(1, min(TICKET_MAX_MIN, mins))
            tok = secrets.token_urlsafe(9)
            with LOCK:
                UPLOAD_TICKET.update({"token": tok, "created": time.time(),
                                      "expire": time.time() + mins * 60,
                                      "uploads": 0, "used": 0})
            base = next((u for u in [f"http://{ip}:{PORT}" for ip in lan_ips()]
                         if "127.0.0.1" not in u), f"http://127.0.0.1:{PORT}")
            log_event(f"📤 生成临时上传码（{mins} 分钟内有效 · 仅允许上传）")
            return self.send_json({"ok": True, "token": tok, "minutes": mins,
                                   "left": mins * 60, "url": f"{base}/?up={tok}"})

        if path == "/api/ticket/stop":
            with LOCK:
                had = bool(UPLOAD_TICKET["token"])
                n_up = UPLOAD_TICKET.get("uploads", 0)
                UPLOAD_TICKET.update({"token": "", "expire": 0})
            if had:
                log_event(f"📤 临时上传码已结束（期间收到 {n_up} 个文件）")
            return self.send_json({"ok": True, "uploads": n_up})

        if path == "/api/devices/name":
            data = self.parse_json_body(body)
            if data is None:
                return self.send_json({"ok": False, "err": "参数错误"}, 400)
            ip = str(data.get("ip", ""))[:40]
            # 2026-10-09 修复两处：
            #  ① 净化不足：此前只删控制字符，`<svg onload=…>` 这类设备名会被管理后台与主页面的
            #     innerHTML 直接渲染成脚本（局域网内任意设备可借此对管理员执行任意操作）；
            #  ② 无校验无上限：ip 可以是任意字符串、条目永不清理 → 内存与 settings.json 无界膨胀，
            #     还能预先给别人的 IP 设定显示名。
            name = "".join(ch for ch in str(data.get("name", ""))
                           if ch not in '<>"\'&\\' and ch >= " ").strip()[:24]
            try:
                ipaddress.ip_address(ip.split("%")[0])
                ip_ok = True
            except ValueError:
                ip_ok = False
            if not ip_ok:
                return self.send_json({"ok": False, "err": "设备地址不合法"}, 400)
            with LOCK:
                if name:
                    DEVICE_NAMES[ip] = name
                else:
                    DEVICE_NAMES.pop(ip, None)
                if len(DEVICE_NAMES) > 200:
                    stale = [k for k in DEVICE_NAMES if k not in DEVICES]
                    for k in stale[:len(DEVICE_NAMES) - 200]:
                        DEVICE_NAMES.pop(k, None)
            save_settings()
            return self.send_json({"ok": True})
        return self.not_found()

    # ---------- DELETE ----------
    def do_DELETE(self):
        self.track()
        if self.is_banned():
            return
        if self.rate_guard():
            return
        if self.reject_bad_host():
            return
        if self.require_auth():
            return
        if self.path.startswith("/api/file/"):
            parts = safe_rel_path(self.path_after("/api/file/"))
            if not parts:
                return self.send_json({"ok": False, "err": "路径非法"}, 400)
            fp = os.path.join(SHARE, *parts)
            name = "/".join(parts)
            if os.path.isfile(fp):
                os.remove(fp)
                print(f"  🗑 已删除：{name}")
                log_event(f"🗑 删除 {name}")
                return self.send_json({"ok": True})
            return self.send_json({"ok": False, "err": "文件不存在"}, 404)
        return self.not_found()


def parse_byte_range(rng, size):
    """解析单段 Range 头（RFC 7233）。
    返回 (start, end) 闭区间 / "unsatisfiable"（应回 416）/ None（忽略该头，回完整内容）。
    仅支持单段，多段请求返回 None（按规范可忽略）。

    2026-10-09 修复两处：
      · 超长数字串：Python 3.11+ 的 int() 受 sys.set_int_max_str_digits（默认 4300）限制，
        `Range: bytes=<5000位数字>-` 会抛 ValueError，异常冒泡后连接被断且刷堆栈；
      · `bytes=5-3`（last < first）属**无效** byte-range-spec（RFC 9110 §14.1.1），
        按规范应忽略该头回 200 全量，此前误判成 416（部分播放器/下载器会直接报错）。"""
    if not rng or size <= 0:
        return None
    m = re.fullmatch(r"\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*", rng)
    if not m:
        return None                      # 多段/非法单位 → 忽略
    first, last = m.group(1), m.group(2)
    if not first and not last:
        return None                      # "bytes=-" 无意义
    if len(first) > 19 or len(last) > 19:
        return "unsatisfiable" if (last and not first) else None
    if not first:
        # 后缀形式 bytes=-N：最后 N 字节
        n = int(last)
        if n == 0:
            return "unsatisfiable"
        start = max(0, size - n)
        return (start, size - 1)
    start = int(first)
    if start >= size:
        return "unsatisfiable"
    if not last:
        return (start, size - 1)         # 开放区间 bytes=N- ：到文件末尾
    end = int(last)
    if end < start:
        return None                      # 无效区间 → 忽略该头（回 200 全量）
    return (start, min(end, size - 1))


def guess_ctype(name):
    ext = os.path.splitext(name)[1].lower()
    return {
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
        ".webp": "image/webp", ".svg": "image/svg+xml", ".ico": "image/x-icon",
        ".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
        ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4", ".flac": "audio/flac",
        ".pdf": "application/pdf", ".txt": "text/plain; charset=utf-8",
        ".html": "text/html; charset=utf-8", ".css": "text/css", ".js": "text/javascript",
        # 文本类一律内联预览（配合 CSP sandbox 防脚本执行）
        ".md": "text/plain; charset=utf-8", ".py": "text/plain; charset=utf-8",
        ".json": "application/json", ".log": "text/plain; charset=utf-8",
        ".ini": "text/plain; charset=utf-8", ".bat": "text/plain; charset=utf-8",
        ".sh": "text/plain; charset=utf-8", ".csv": "text/plain; charset=utf-8",
        ".yml": "text/plain; charset=utf-8", ".yaml": "text/plain; charset=utf-8",
        ".xml": "text/plain; charset=utf-8", ".c": "text/plain; charset=utf-8",
        ".cpp": "text/plain; charset=utf-8", ".java": "text/plain; charset=utf-8",
        ".h": "text/plain; charset=utf-8", ".ts": "text/plain; charset=utf-8",
    }.get(ext, "application/octet-stream")


_ICON_CACHE = {}          # size -> PNG 字节（512×512 逐像素生成，不该每个请求重算一遍）


def make_icon_png(size=192):
    """纯标准库生成 PNG 图标（橙色圆角方块 + 白色闪电），零 PIL 依赖"""
    try:
        size = int(size)
    except (TypeError, ValueError):
        size = 192
    size = max(8, min(1024, size))     # 2026-10-09：非法尺寸不再产出非法 PNG（宽高为 0）
    bg = (255, 138, 61)
    white = (255, 255, 255)
    r2 = size / 2
    k = size * 0.20          # 圆角半径
    bolt = [(0.58, 0.04), (0.24, 0.56), (0.46, 0.56), (0.34, 0.96),
            (0.76, 0.42), (0.52, 0.42), (0.64, 0.04)]

    def in_bolt(x, y):
        x_n, y_n = x / size, y / size
        inside = False
        j = len(bolt) - 1
        for i2, (px, py) in enumerate(bolt):
            if (py > y_n) != (bolt[j][1] > y_n):
                cross = (bolt[j][0] - px) * (y_n - py) / (bolt[j][1] - py) + px
                if x_n < cross:
                    inside = not inside
            j = i2
        return inside

    rows = []
    for y in range(size):
        row = bytearray(b"\x00")
        for x in range(size):
            dx, dy = abs(x - r2), abs(y - r2)
            if dx > r2 - k and dy > r2 - k:
                ddx, ddy = dx - (r2 - k), dy - (r2 - k)
                if ddx * ddx + ddy * ddy > k * k:
                    row += b"\x00\x00\x00\x00"   # 圆角外透明
                    continue
            c = white if in_bolt(x, y) else bg
            row += bytes(c)
        rows.append(bytes(row))
    raw = b"".join(rows)
    def chunk(tag, payload):
        return (struct.pack(">I", len(payload)) + tag + payload
                + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


class Server(socketserver.ThreadingTCPServer):
    # allow_reuse_address 保持 True：Windows 上它就是 SO_REUSEADDR，代价是本机其它进程也能
    # 绑同一端口（理论上可劫持）。改成 False / SO_EXCLUSIVEADDRUSE 会让「关掉服务后立刻重启」
    # 在 TIME_WAIT 期间绑定失败、被迫换端口 —— 日常使用代价更高，故权衡后保留。
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128     # 默认只有 5：多设备同时刷新页面/扫码时可能被拒连

    def handle_error(self, request, client_address):
        """客户端提前断开（关页面/取消上传/手机锁屏）是常态，
        不该在 stderr 刷完整堆栈。只静默连接类异常，其余仍照常打印。"""
        import sys as _sys
        exc = _sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError,
                            BrokenPipeError, TimeoutError, socket.timeout)):
            return
        super().handle_error(request, client_address)


# ================= frp 内网穿透集成（内置下载/配置/启停/状态） =================
def frp_installed():
    """是否装好了可用的 frpc.exe。

    2026-10-09 修复：不再只看文件是否存在 —— 下载中断会留下半截 exe，
    只判 isfile 会显示「已安装」，点启动却报一个与真实原因无关的错。"""
    try:
        if not os.path.isfile(FRP_EXE):
            return False
        if os.path.getsize(FRP_EXE) < 3 * 1024 * 1024:
            return False
        with open(FRP_EXE, "rb") as f:
            return f.read(2) == b"MZ"
    except OSError:
        return False


FRP_MIRRORS = [
    "https://ghfast.top/",          # 国内加速镜像（优先，速度快）
    "https://gh-proxy.com/",
    "",                             # 直连 GitHub（回退）
]


def frp_download():
    """下载 frp 并解压出 frpc.exe（约 14MB）：多源自动重试（镜像优先）"""
    import io
    os.makedirs(FRP_DIR, exist_ok=True)
    path = f"fatedier/frp/releases/download/v{FRP_VERSION}/frp_{FRP_VERSION}_windows_amd64.zip"
    last_err = ""
    for prefix in FRP_MIRRORS:
        url = prefix + "https://github.com/" + path
        name = "镜像" if prefix else "GitHub"
        log_event(f"⬇ 正在下载 frp v{FRP_VERSION}（{name}）…")
        # 2026-10-09 修复三处：
        #  · 临时文件名固定（_frp.zip）→ 改用 tempfile 唯一名，并发下载不再互相踩踏；
        #  · 下载无体积上限 → 加上限（镜像被劫持时可一路写满磁盘）；
        #  · 解压直接写最终 FRP_EXE、校验却在写完之后 → 改为先写 .tmp，校验通过才 os.replace。
        #    否则失败会留下半截 exe，而 frp_installed() 只看 isfile，界面显示"已安装"、
        #    点启动却报一个与真实原因无关的错。
        tmp_zip = None
        exe_tmp = FRP_EXE + ".tmp"
        try:
            fd, tmp_zip = tempfile.mkstemp(dir=FRP_DIR, suffix=".zip")
            req = urllib.request.Request(url, headers={"User-Agent": "feichuan"})
            with urllib.request.urlopen(req, timeout=45) as resp, os.fdopen(fd, "wb") as f:
                total = 0
                while True:
                    blk = resp.read(262144)
                    if not blk:
                        break
                    total += len(blk)
                    if total > 60 * 1024 * 1024:
                        raise ValueError("下载体积异常（超过 60MB）")
                    f.write(blk)
            if os.path.getsize(tmp_zip) < 5 * 1024 * 1024:
                raise ValueError("下载不完整")
            with zipfile.ZipFile(tmp_zip) as z:
                target = next((n for n in z.namelist() if n.endswith("/frpc.exe")), None)
                if not target:
                    raise ValueError("压缩包里没找到 frpc.exe")
                with z.open(target) as src, open(exe_tmp, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            # 落地校验：必须是可执行的 Windows PE 文件，防止镜像返回错误页面
            if os.path.getsize(exe_tmp) < 3 * 1024 * 1024:
                raise ValueError("frpc.exe 大小异常")
            with open(exe_tmp, "rb") as chk:
                if chk.read(2) != b"MZ":
                    raise ValueError("frpc.exe 不是有效的 Windows 可执行文件")
            os.replace(exe_tmp, FRP_EXE)      # 只有校验通过才让它上线
            os.remove(tmp_zip)
            log_event(f"✅ frp 下载完成（{name}）")
            return True, "下载完成，可以启动穿透了"
        except Exception as e:
            last_err = str(e)[:80]
            log_event(f"⚠ {name} 下载失败：{last_err}")
            for _p in (tmp_zip, exe_tmp):
                try:
                    if _p and os.path.exists(_p):
                        os.remove(_p)
                except OSError:
                    pass
            continue
    return False, f"所有下载源都失败了：{last_err}（可手动把 frpc.exe 放到 frp 目录）"


def _toml_str(v):
    """转义 TOML 双引号字符串，防止注入配置（引号/反斜杠/控制字符）。

    2026-10-09 修复：**先截断、再转义** —— 此前截断发生在转义之后，若值第 199 位
    恰好是反斜杠，转义出的 `\\\\` 会被截成单个 `\\`，在 TOML 基本字符串里吞掉收尾引号，
    导致 frpc 报配置解析错误（token 没有任何字符/长度校验，是唯一能触发的入口）。"""
    v = str(v)[:200]
    v = v.replace("\\", "\\\\").replace('"', '\\"')
    v = "".join(ch for ch in v if ch == "\t" or (ord(ch) >= 32 and ord(ch) != 127))
    return v


def frp_valid_server(sv):
    """服务器地址白名单校验：只允许域名/IP 字符，防注入与误填"""
    return bool(re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9.\-]{0,251}[A-Za-z0-9])?", sv or ""))


def frp_write_conf(server, port, token, remote_port, user="", proxy_name=""):
    """生成 frpc.toml（官方 v0.52+ TOML 格式）。

    认证支持两种并存：
      · user  —— 第三方 frp 面板（frpMgr / 各类一键脚本）发放的"用户"标识
      · token —— 标准 frps 的 [auth] 段 token

    proxy_name：第三方面板型服务端要求使用**面板里已注册的隧道名**，
    不能自定义，否则报「未找到代理 xxx 的活跃隧道」。留空则用默认名。
    """
    os.makedirs(FRP_DIR, exist_ok=True)
    conf = ["# 由飞传自动生成 —— frp 客户端配置",
            'serverAddr = "%s"' % _toml_str(server),
            "serverPort = %d" % int(port)]
    if user:
        conf.append('user = "%s"' % _toml_str(user))
    if token:
        conf += ["", "[auth]", 'method = "token"', 'token = "%s"' % _toml_str(token)]
    name = _toml_str(proxy_name) if proxy_name else ("feichuan-%d" % PORT)
    # 记住本次使用的参数，供管理后台直接启停穿透（避免后台需要重新填写）
    with LOCK:
        ADMIN["frpCfg"] = {"server": server, "port": int(port), "token": token,
                           "remotePort": int(remote_port), "user": user,
                           "proxyName": proxy_name}
    conf += ["", "[[proxies]]",
             'name = "%s"' % name,
             'type = "tcp"',
             'localIP = "127.0.0.1"',
             "localPort = %d" % PORT,
             "remotePort = %d" % int(remote_port)]
    # 传输层：加快大文件上传
    conf += ["", "transport.useEncryption = true", "transport.useCompression = true"]
    with open(FRP_CONF, "w", encoding="utf-8") as f:
        f.write("\n".join(conf) + "\n")
    return FRP_CONF


def frp_read_conf():
    """读取 frp/frpc.toml 里已有的配置，供 GUI 回填输入框。

    2026-09-09 新增（用户反馈"frp 那栏是空的，我不知道怎么填"）：配置其实早就写在
    这台机器的 frpc.toml 里了，但 GUI 表单每次启动都是空白 —— 现在把它读出来回填，
    并在界面上标出每一项该怎么填。轻量解析，不引第三方 TOML 库；字段缺失就留空。"""
    cfg = {"server": "", "port": "", "user": "", "token": "", "remotePort": "", "proxyName": ""}
    try:
        txt = open(FRP_CONF, encoding="utf-8").read()
    except OSError:
        return cfg

    def grab(key):
        m2 = re.search(r'(?m)^\s*%s\s*=\s*"?([^"\r\n]*?)"?\s*$' % re.escape(key), txt)
        return m2.group(1).strip() if m2 else ""

    cfg["server"] = grab("serverAddr")
    cfg["port"] = grab("serverPort")
    cfg["user"] = grab("user")
    cfg["token"] = grab("token")          # 在 [auth] 段里
    cfg["remotePort"] = grab("remotePort")
    cfg["proxyName"] = grab("name")       # [[proxies]] 段里的隧道名
    return cfg


def frp_start(server, port, token, remote_port, user="", proxy_name=""):
    """启动 frpc 子进程（无窗口），返回 (ok, 消息)"""
    if not frp_installed():
        return False, "frp 未安装，请先点击下载"
    if not frp_valid_server(server):
        return False, "服务器地址不合法（只能填域名或 IP，不含空格/引号）"
    if user and not re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", user):
        return False, "用户标识不合法（只允许字母数字下划线横线）"
    if proxy_name and not re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", proxy_name):
        return False, "隧道名不合法（只允许字母数字下划线横线）"
    try:
        port, remote_port = int(port), int(remote_port)
    except (TypeError, ValueError):
        return False, "端口必须是数字"
    if not (0 < port < 65536) or not (0 < remote_port < 65536):
        return False, "端口超出范围（1-65535）"
    if remote_port == PORT:
        return False, "远程端口不能和本地端口相同（本机已占用）"
    # 检查-写配置-启动 全程持锁：并发两次 /api/frp/start 否则会各起一个 frpc，
    # 且第一个进程对象被覆盖后再也无法停止（永久泄漏并持续暴露到公网）
    with FRP_LOCK:
        if FRP["proc"] and FRP["proc"].poll() is None:
            return False, "穿透已在运行，请先停止"
        try:
            frp_write_conf(server, port, token, remote_port, user=user, proxy_name=proxy_name)
        except OSError as e:
            return False, f"写入配置失败：{e}"
        logf = None
        try:
            logf = open(FRP_LOG, "w", encoding="utf-8", errors="replace")
            creation = 0
            if os.name == "nt":
                creation = 0x08000000   # CREATE_NO_WINDOW：不弹黑框
            proc = subprocess.Popen([FRP_EXE, "-c", FRP_CONF], stdout=logf, stderr=subprocess.STDOUT,
                                    cwd=FRP_DIR, creationflags=creation)
            FRP["proc"] = proc
            FRP["remoteHost"] = server
            FRP["remotePort"] = remote_port
            FRP["startedAt"] = time.time()
            FRP["lastErr"] = ""
            # 1.2 秒后检查是否秒退（配置错/服务端拒绝会立刻退出）
            time.sleep(1.2)
            if proc.poll() is not None:
                FRP["lastErr"] = frp_tail()
                FRP["proc"] = None
                return False, "frpc 启动即退出（服务器地址/端口/Token 是否正确？），请看下方日志"
            log_event(f"🌐 穿透已启动 → {server}:{remote_port}")
            return True, f"穿透已启动 → {server}:{remote_port}"
        except Exception as e:
            FRP["lastErr"] = str(e)
            FRP["proc"] = None
            return False, f"启动失败：{str(e)[:100]}"
        finally:
            # 子进程已持有自己的句柄，父进程侧及时释放，避免句柄泄漏
            if logf is not None:
                try:
                    logf.close()
                except Exception:
                    pass


def frp_kill_orphans():
    """清理「父进程已死」的孤儿 frpc。

    场景：飞传被强杀（任务管理器结束任务 / Stop-Process -Force）时，
    atexit 钩子没有机会执行，frpc 就变成孤儿继续连着公网 ——
    既占着隧道名（下次启动报 already exists），也让"已关闭"的共享仍在暴露。
    """
    if os.name != "nt":
        return 0
    killed = 0
    try:
        # 只认飞传目录下那个 frpc.exe，避免误杀用户别的 frp 客户端
        target = os.path.normcase(os.path.abspath(FRP_EXE))
        out = subprocess.run(
            ["wmic", "process", "where", "name='frpc.exe'", "get",
             "ProcessId,ParentProcessId,ExecutablePath", "/format:csv"],
            capture_output=True, text=True, timeout=8,
            creationflags=0x08000000).stdout
        for line in out.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 4 or not parts[-1].isdigit():
                continue
            path = os.path.normcase(os.path.abspath(parts[1])) if parts[1] else ""
            if path != target:
                continue
            pid2, ppid = int(parts[-1]), int(parts[-2])
            # 父进程还在 → 说明是别的实例在正常使用，别动
            alive = subprocess.run(["tasklist", "/FI", f"PID eq {ppid}"],
                                   capture_output=True, text=True, timeout=8,
                                   creationflags=0x08000000).stdout
            if str(ppid) in alive:
                continue
            subprocess.run(["taskkill", "/F", "/PID", str(pid2)],
                           capture_output=True, text=True, timeout=8,
                           creationflags=0x08000000)
            killed += 1
    except Exception:
        pass
    return killed


def frp_stop():
    # 锁内只取走引用并清空状态，终止（可能阻塞数秒）放到锁外做
    with FRP_LOCK:
        proc = FRP.get("proc")
        FRP["proc"] = None
        FRP["remoteHost"] = ""
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass
        except Exception:
            pass
        log_event("🌐 穿透已停止")
        return True, "已停止"
    return True, "本来就没在运行"


def frp_tail(lines=12):
    try:
        with open(FRP_LOG, encoding="utf-8", errors="replace") as f:
            return "".join(f.readlines()[-lines:])
    except OSError:
        return ""


def frp_alive():
    with FRP_LOCK:
        p = FRP.get("proc")
    return bool(p and p.poll() is None)


def frp_state():
    """线程安全地读取穿透状态快照（供 /api/frp 展示）"""
    with FRP_LOCK:
        proc = FRP.get("proc")
        return {
            "running": bool(proc and proc.poll() is None),
            "remoteHost": FRP.get("remoteHost", ""),
            "remotePort": FRP.get("remotePort", 0),
            "startedAt": FRP.get("startedAt", 0),
        }


def frp_shutdown():
    """退出路径统一入口：回收 frpc 子进程并清理其日志句柄。
    挂到 atexit，保证 GUI 关闭 / Ctrl+C / 异常退出都不留孤儿进程。"""
    try:
        frp_stop()
    except Exception:
        pass


atexit.register(frp_shutdown)   # 兜底：任何退出路径都回收 frpc，避免穿透残留


SW_JS = r'''/* 缓存名带版本：代码更新后旧缓存自动失效（否则页面永远停在旧版） */
const CACHE = 'ft-static-v__BUILD__';
self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('message', e => {
  if (e.data && e.data.type === 'skip-waiting') self.skipWaiting();
});
self.addEventListener('activate', e => e.waitUntil((async () => {
  // 清掉所有旧版本缓存
  const keys = await caches.keys();
  await Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k)));
  await clients.claim();
})()));
self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (url.pathname.startsWith('/api/')) return;   // API 永远走网络
  if (e.request.method !== 'GET') return;
  // 网络优先、失败回退缓存：既保证拿到最新页面，又保留离线可用
  e.respondWith((async () => {
    try {
      const resp = await fetch(e.request);
      if (resp && resp.ok) {
        const cache = await caches.open(CACHE);
        cache.put(e.request, resp.clone());
      }
      return resp;
    } catch (err) {
      const cache = await caches.open(CACHE);
      const hit = await cache.match(e.request);
      if (hit) return hit;
      throw err;
    }
  })());
});'''

# 用本文件内容的指纹做缓存版本号：代码一改就变，Service Worker 缓存自动失效。
# 之前缓存名写死 'ft-static-v1' 且 cache-first，导致改了页面但浏览器永远显示旧版。
try:
    with open(os.path.abspath(__file__), "rb") as _f:
        _BUILD = hashlib.sha1(_f.read()).hexdigest()[:10]
except Exception:
    _BUILD = str(int(time.time()))
SW_JS = SW_JS.replace("__BUILD__", _BUILD)


def autoclean_loop():
    """按设置的保留天数自动清理共享文件夹（每 15 分钟检查一次）。

    ⚠ 安全要点（2026-10-09 修复 P0）：此前用「文件修改时间」判龄并 os.remove 直接删除，
    用户手动复制 / 解压进共享文件夹的老文件（Explorer 复制、7-Zip 解压都会保留原时间戳）
    会在 15 分钟内被**永久删除**、无法恢复。现在：
      · 判据改为「mtime 与 ctime（创建时间）**都**超期」——复制/解压进来的文件 ctime 是新的；
      · 不再直接删除，而是移入 ROOT\\回收站\\<日期>\\，可随时找回；
      · 日志里记录被移走的文件路径（此前只记数量，事后无法追溯）；
      · 跳过 junction（目录联接）——它不是符号链接，os.walk 会进入并越界删除。"""
    while True:
        try:
            days = SETTINGS.get("autocleanDays") or 0
            if days:
                cutoff = time.time() - days * DAY
                moved = []
                for root2, dirs2, files2 in os.walk(SHARE):
                    dirs2[:] = [d for d in dirs2 if not _is_junction(os.path.join(root2, d))]
                    for f in files2:
                        fp = os.path.join(root2, f)
                        try:
                            if os.path.getmtime(fp) >= cutoff or os.path.getctime(fp) >= cutoff:
                                continue    # 任一时间较新 → 视为用户刚放进来，不动
                            rel = os.path.relpath(fp, SHARE)
                            dst = os.path.join(TRASH_DIR, time.strftime("%Y%m%d"), rel)
                            os.makedirs(os.path.dirname(dst), exist_ok=True)
                            shutil.move(fp, dst)
                            moved.append(rel)
                        except OSError:
                            pass
                if moved:
                    head = "、".join(moved[:10]) + ("…" if len(moved) > 10 else "")
                    log_event(f"🧹 自动清理 {len(moved)} 个超过 {days} 天的文件（已移入 回收站，可恢复）：{head}")
        except Exception:
            pass
        time.sleep(900)


def pin_expiry_loop():
    """定期让过期的随机码失效（每 60 秒检查一次）。
    随机码最长有效 RANDOM_PIN_TTL（可用 --pin-ttl 配置），到期自动移除并播报。"""
    while True:
        try:
            n = pin_purge_expired()
            if n:
                log_event(f"⏰ {n} 个随机连接码已到期失效")
                with LOCK:
                    left = len(PINS)
                if not left:
                    log_event("🔓 已无有效连接码（仅剩局域网免密钥访问）")
        except Exception:
            pass
        time.sleep(60)


# ================= 网页界面（内置） =================
# ── UI Skin System v1.0 ───────────────────────────────────────────────────────
# 「控件写行为，Token 写长相」：组件 CSS 只引用 var(--xxx)，换肤只改 <html data-skin="...">。
# 6 套皮肤 × 29 Token 的取值来自规范（skin-tokens.css）；额外补 2 个 Token：
#   --primary-rgb / --accent-rgb —— 旧样式里有大量 rgba(127,208,255,.x) 这类写法，
#   必须能跟着皮肤走（利用 CSS 变量在 rgb() 里做分量替换）。
SKIN_CSS = r'''
/* qinglan 青蓝 · 浅色 · 冷静工具感（默认） */
html[data-skin="qinglan"]{
  --primary:#4f8cff; --primary-hover:#3a75e6; --primary-soft:#e8f0fe; --primary-soft-hover:#d9e8fd; --on-primary:#ffffff;
  --bg:#f4f5f9; --card:#ffffff; --card-2:#f7f8fc; --text:#1a1a2e; --text-sec:#8c8fa6; --text-disabled:#b9bccd;
  --border:#e6e8f0; --divider:#eef0f5;
  --success:#16a34a; --success-soft:#e9f9ef; --warning:#d97706; --warning-soft:#fdf3e3; --danger:#ef4444; --danger-soft:#fdecec;
  --shadow:0 2px 12px rgba(26,26,46,.05); --shadow-hover:0 6px 24px rgba(26,26,46,.10);
  --glow:0 4px 14px rgba(79,140,255,.35); --ring:rgba(79,140,255,.18); --mask:rgba(26,26,46,.45);
  --grad-a:#4f8cff; --grad-b:#7c3aed; --r-sm:8px; --r-md:12px; --r-lg:16px;
  --primary-rgb:79,140,255; --accent-rgb:124,58,237;
}
/* mohei 夜墨 · 深色 · 常驻后台工具（最接近飞传原本的深蓝观感） */
html[data-skin="mohei"]{
  --primary:#6ea0ff; --primary-hover:#85b1ff; --primary-soft:rgba(110,160,255,.16); --primary-soft-hover:rgba(110,160,255,.26); --on-primary:#10131c;
  --bg:#16181f; --card:#21242d; --card-2:#2a2e39; --text:#edf0f7; --text-sec:#949aab; --text-disabled:#5b6070;
  --border:#343846; --divider:#2b2f3b;
  --success:#34d399; --success-soft:rgba(52,211,153,.15); --warning:#fbbf24; --warning-soft:rgba(251,191,36,.15); --danger:#f87171; --danger-soft:rgba(248,113,113,.15);
  --shadow:0 2px 12px rgba(0,0,0,.40); --shadow-hover:0 6px 24px rgba(0,0,0,.55);
  --glow:0 4px 14px rgba(110,160,255,.28); --ring:rgba(110,160,255,.30); --mask:rgba(0,0,0,.62);
  --grad-a:#6ea0ff; --grad-b:#a78bfa; --r-sm:8px; --r-md:12px; --r-lg:16px;
  --primary-rgb:110,160,255; --accent-rgb:167,139,250;
}
/* songlv 松绿 · 浅色 · 健康/效率 */
html[data-skin="songlv"]{
  --primary:#10b981; --primary-hover:#0ca673; --primary-soft:#e5f7ef; --primary-soft-hover:#d3f0e3; --on-primary:#ffffff;
  --bg:#f2f6f3; --card:#ffffff; --card-2:#f4f9f6; --text:#17241d; --text-sec:#7d8b83; --text-disabled:#adb9b1;
  --border:#dfeae3; --divider:#e9f1ec;
  --success:#16a34a; --success-soft:#e9f9ef; --warning:#d97706; --warning-soft:#fdf3e3; --danger:#ef4444; --danger-soft:#fdecec;
  --shadow:0 2px 12px rgba(23,36,29,.05); --shadow-hover:0 6px 24px rgba(23,36,29,.10);
  --glow:0 4px 14px rgba(16,185,129,.32); --ring:rgba(16,185,129,.18); --mask:rgba(23,36,29,.45);
  --grad-a:#10b981; --grad-b:#14b8a6; --r-sm:10px; --r-md:14px; --r-lg:18px;
  --primary-rgb:16,185,129; --accent-rgb:20,184,166;
}
/* kongzi 空紫 · 浅色 · 创意/AI */
html[data-skin="kongzi"]{
  --primary:#8b5cf6; --primary-hover:#7644e3; --primary-soft:#f1ebfe; --primary-soft-hover:#e5dbfc; --on-primary:#ffffff;
  --bg:#f5f4fa; --card:#ffffff; --card-2:#f8f6fd; --text:#23203a; --text-sec:#8f8aa8; --text-disabled:#b6b2c9;
  --border:#e8e5f2; --divider:#efecf7;
  --success:#16a34a; --success-soft:#e9f9ef; --warning:#d97706; --warning-soft:#fdf3e3; --danger:#ef4444; --danger-soft:#fdecec;
  --shadow:0 2px 12px rgba(35,32,58,.05); --shadow-hover:0 6px 24px rgba(35,32,58,.10);
  --glow:0 4px 14px rgba(139,92,246,.32); --ring:rgba(139,92,246,.18); --mask:rgba(35,32,58,.45);
  --grad-a:#8b5cf6; --grad-b:#d946ef; --r-sm:10px; --r-md:16px; --r-lg:20px;
  --primary-rgb:139,92,246; --accent-rgb:217,70,239;
}
/* xiaocheng 霞橙 · 浅色暖调 · 社交/活动 */
html[data-skin="xiaocheng"]{
  --primary:#ef7016; --primary-hover:#d65f08; --primary-soft:#fdf0e2; --primary-soft-hover:#fbe4cc; --on-primary:#ffffff;
  --bg:#f9f5ef; --card:#fffdfa; --card-2:#faf4ec; --text:#2a2118; --text-sec:#948676; --text-disabled:#bdb1a2;
  --border:#eee3d3; --divider:#f3eabd;
  --success:#16a34a; --success-soft:#e9f9ef; --warning:#b45309; --warning-soft:#fbf0dd; --danger:#e5484d; --danger-soft:#fdebed;
  --shadow:0 2px 12px rgba(42,33,24,.06); --shadow-hover:0 6px 24px rgba(42,33,24,.12);
  --glow:0 4px 14px rgba(239,112,22,.32); --ring:rgba(239,112,22,.18); --mask:rgba(42,33,24,.45);
  --grad-a:#f59e0b; --grad-b:#ef4444; --r-sm:12px; --r-md:16px; --r-lg:20px;
  --primary-rgb:239,112,22; --accent-rgb:239,68,68;
}
/* xuanqing 玄青 · OLED 纯黑 · 高对比极客 */
html[data-skin="xuanqing"]{
  --primary:#2dd4bf; --primary-hover:#4ae3d0; --primary-soft:rgba(45,212,191,.14); --primary-soft-hover:rgba(45,212,191,.24); --on-primary:#06231f;
  --bg:#05070c; --card:#10141c; --card-2:#171c26; --text:#e9edf5; --text-sec:#8b93a5; --text-disabled:#4c5364;
  --border:#232a37; --divider:#1b212c;
  --success:#34d399; --success-soft:rgba(52,211,153,.14); --warning:#fbbf24; --warning-soft:rgba(251,191,36,.14); --danger:#fb7185; --danger-soft:rgba(251,113,133,.14);
  --shadow:0 2px 12px rgba(0,0,0,.55); --shadow-hover:0 6px 24px rgba(0,0,0,.70);
  --glow:0 4px 16px rgba(45,212,191,.30); --ring:rgba(45,212,191,.35); --mask:rgba(0,0,0,.75);
  --grad-a:#2dd4bf; --grad-b:#38bdf8; --r-sm:10px; --r-md:14px; --r-lg:20px;
  --primary-rgb:45,212,191; --accent-rgb:56,189,248;
}
/* 未设置 data-skin 时按青蓝渲染（兜底） */
html:not([data-skin]){ --primary:#4f8cff; --primary-hover:#3a75e6; --primary-soft:#e8f0fe; --primary-soft-hover:#d9e8fd; --on-primary:#ffffff;
  --bg:#f4f5f9; --card:#ffffff; --card-2:#f7f8fc; --text:#1a1a2e; --text-sec:#8c8fa6; --text-disabled:#b9bccd;
  --border:#e6e8f0; --divider:#eef0f5;
  --success:#16a34a; --success-soft:#e9f9ef; --warning:#d97706; --warning-soft:#fdf3e3; --danger:#ef4444; --danger-soft:#fdecec;
  --shadow:0 2px 12px rgba(26,26,46,.05); --shadow-hover:0 6px 24px rgba(26,26,46,.10);
  --glow:0 4px 14px rgba(79,140,255,.35); --ring:rgba(79,140,255,.18); --mask:rgba(26,26,46,.45);
  --grad-a:#4f8cff; --grad-b:#7c3aed; --r-sm:8px; --r-md:12px; --r-lg:16px;
  --primary-rgb:79,140,255; --accent-rgb:124,58,237; }
'''

UI_HTML = r'''<!DOCTYPE html>
<html lang="zh-CN" data-skin="qinglan">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="theme-color" content="#0f2b46">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="apple-touch-icon" href="/icon.png">
<title>飞传 · 局域网文件互传</title>
<style>/*__SKIN__*/
* { margin: 0; padding: 0; box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
body {
  min-height: 100vh; font-family: "Microsoft YaHei", "PingFang SC", sans-serif;
  background: linear-gradient(160deg, var(--bg) 0%, var(--card) 45%, var(--bg) 100%);
  color: var(--text); padding: 18px 14px 40px; user-select: none;
}
.wrap { max-width: 1060px; margin: 0 auto; }
header { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 16px; }
.logo { font-size: 30px; }
h1 { font-size: 26px; letter-spacing: 2px; }
.sub { color: var(--text-sec); font-size: 13px; margin-top: 3px; }
.pcname { margin-left: auto; background: rgba(255,255,255,.1); border-radius: 999px; padding: 6px 14px; font-size: 13px; }
.qr-card {
  display: flex; gap: 14px; align-items: center; background: rgba(255,255,255,.08);
  border: 1px solid rgba(255,255,255,.14); border-radius: 16px; padding: 12px 16px; margin-bottom: 16px;
}
.qr-card canvas { border-radius: 10px; background: #fff; width: 116px; height: 116px; }
.qr-card .t { font-size: 14px; line-height: 1.7; }
.qr-card .u { font-weight: 800; color: var(--primary); word-break: break-all; }
.grid { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
/* 窄屏：单列排布，二维码改为竖排（**不隐藏** —— 手机也要能扫码/转发） */
@media (max-width: 760px) {
  .grid { grid-template-columns: 1fr; }
  .qr-card { flex-direction: column; text-align: center; }
  .qr-card .t { font-size: 13px; }
}
.card {
  border: 1px solid transparent;
  border-radius: 16px; padding: 16px; backdrop-filter: blur(4px);
  background: linear-gradient(rgba(20,48,78,.72), rgba(16,40,66,.78)) padding-box,
              linear-gradient(135deg, rgba(var(--primary-rgb),.55), rgba(var(--accent-rgb),.28) 50%, rgba(var(--primary-rgb),.2)) border-box;
}
.card h2 { font-size: 15px; color: var(--text); margin-bottom: 12px; display: flex; align-items: center; gap: 6px; }
.card h2 .act { margin-left: auto; }
.btn {
  border: none; font-family: inherit; font-weight: 700; font-size: 13px; cursor: pointer;
  background: rgba(var(--primary-rgb),.18); color: var(--text); border-radius: 999px; padding: 6px 14px;
  transition: transform .08s;
}
.btn:active { transform: scale(.95); }
.btn.danger { background: rgba(255,120,120,.18); color: var(--danger); }
#drop {
  border: 2px dashed rgba(var(--primary-rgb),.45); border-radius: 14px; padding: 26px 14px;
  text-align: center; cursor: pointer; transition: background .15s, border-color .15s;
}
#drop:hover, #drop.over { background: rgba(var(--primary-rgb),.1); border-color: var(--primary); }
#drop .big { font-size: 34px; display: inline-block; }
#drop .t { margin-top: 6px; font-size: 14px; color: var(--text); }
#drop .s { margin-top: 3px; font-size: 12px; color: var(--text-sec); }
.up-item { margin-top: 10px; font-size: 12.5px; }
.up-item .name { display: flex; justify-content: space-between; gap: 8px; }
.up-item .bar { height: 6px; border-radius: 3px; background: rgba(255,255,255,.12); margin-top: 5px; overflow: hidden; }
.up-item .bar i { display: block; height: 100%; width: 0; background: linear-gradient(90deg, var(--primary), var(--primary)); border-radius: 3px; transition: width .15s; }
.up-item .sp { color: var(--text-sec); }
#files { display: flex; flex-direction: column; gap: 8px; max-height: 420px; overflow: auto; }
.f-row {
  display: flex; align-items: center; gap: 10px; background: rgba(255,255,255,.06);
  border-radius: 12px; padding: 9px 12px;
}
.f-ico {
  font-size: 20px; background: rgba(var(--primary-rgb),.13); border-radius: 10px;
  width: 40px; height: 40px; display: flex; align-items: center; justify-content: center; flex-shrink: 0;
}
::-webkit-scrollbar { width: 8px; height: 8px; }
::-webkit-scrollbar-thumb { background: rgba(var(--primary-rgb),.3); border-radius: 4px; }
::-webkit-scrollbar-track { background: transparent; }
#chat-send { background: linear-gradient(135deg, var(--primary), var(--primary-hover)); border: none; }
#chat-send:hover { filter: brightness(1.12); }
#drop .big { display: inline-block; animation: bob 2.4s ease-in-out infinite; }
.f-body { flex: 1; min-width: 0; }
.f-name { font-size: 13.5px; font-weight: 700; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.f-meta { font-size: 11.5px; color: var(--text-sec); margin-top: 2px; }
.f-act { display: flex; gap: 6px; }
.icon-btn {
  border: none; background: rgba(255,255,255,.1); color: var(--text); width: 30px; height: 30px;
  border-radius: 9px; cursor: pointer; font-size: 14px;
}
.icon-btn:hover { background: rgba(255,255,255,.2); }
.empty { text-align: center; color: var(--text-sec); font-size: 13px; padding: 26px 0; }
#msgs {
  height: 250px; overflow-y: auto; display: flex; flex-direction: column; gap: 8px;
  padding: 8px; background: rgba(0,0,0,.16); border-radius: 12px;
}
.bubble {
  max-width: 80%; padding: 8px 12px; border-radius: 14px; font-size: 13px;
  cursor: pointer; word-break: break-all; line-height: 1.55;
  animation: bubbleIn .28s cubic-bezier(.2,1.2,.4,1) both;
}
.bubble.self { align-self: flex-end; background: linear-gradient(135deg, var(--primary), var(--primary-hover)); border-bottom-right-radius: 4px; }
.bubble.other { align-self: flex-start; background: rgba(255,255,255,.13); border-bottom-left-radius: 4px; }
.bubble.sys {
  align-self: center; background: rgba(var(--primary-rgb),.12); color: var(--text-sec);
  font-size: 11.5px; cursor: default; padding: 4px 14px; border-radius: 999px;
}
.bubble.sys:hover { transform: none; }
.b-meta { font-size: 10px; opacity: .72; margin-bottom: 2px; }
@keyframes bubbleIn { from { transform: translateY(10px) scale(.94); opacity: 0; } to { transform: none; opacity: 1; } }
.chat-row { display: flex; gap: 8px; margin-top: 10px; align-items: stretch; }
#chat-in {
  flex: 1; resize: none; border: 1px solid rgba(255,255,255,.18); border-radius: 10px;
  background: rgba(0,0,0,.2); color: var(--text); padding: 9px 10px;
  font-family: inherit; font-size: 13px; outline: none; min-height: 40px; max-height: 110px;
}
#chat-in:focus { border-color: var(--primary); }
#clip-send { width: 44px; font-size: 17px; border-radius: 10px; }
.row { display: flex; gap: 8px; margin-top: 10px; align-items: center; }
.d-row { display: flex; align-items: center; gap: 10px; font-size: 13px; padding: 7px 4px; border-bottom: 1px dashed rgba(255,255,255,.08); }
.d-row .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--success); box-shadow: 0 0 6px var(--success); }
.d-row .ip { font-weight: 700; }
.d-row .pl { margin-left: auto; color: var(--text-sec); font-size: 12px; }
footer { text-align: center; color: #6f93b4; font-size: 12px; margin-top: 22px; line-height: 1.8; }
#lock {
  position: fixed; inset: 0; background: rgba(8,20,34,.92); backdrop-filter: blur(6px);
  display: flex; align-items: center; justify-content: center; z-index: 50;
}
#lock .panel { text-align: center; }
#lock .t { font-size: 17px; margin-bottom: 14px; }
#lock input {
  width: 160px; text-align: center; font-size: 26px; letter-spacing: 8px; padding: 10px;
  border-radius: 12px; border: 2px solid rgba(var(--primary-rgb),.5); background: rgba(0,0,0,.3); color: #fff; outline: none;
  transition: border-color .2s, box-shadow .2s;
}
#lock input.ok { border-color: var(--success); box-shadow: 0 0 14px rgba(126,217,87,.55); }
#lock input.bad { border-color: #ff8080; box-shadow: 0 0 14px rgba(255,128,128,.45); }
#lock .pin-hint { color: var(--text-sec); font-size: 12px; margin-top: 8px; min-height: 16px; }
#lock .err { color: var(--danger); font-size: 13px; margin-top: 6px; min-height: 18px; font-weight: 700; }
@keyframes shake {
  0%, 100% { transform: translateX(0); }
  20% { transform: translateX(-8px); }
  40% { transform: translateX(7px); }
  60% { transform: translateX(-5px); }
  80% { transform: translateX(3px); }
}
#lock .panel.shake { animation: shake .42s; }
#toasts { position: fixed; bottom: 18px; left: 50%; transform: translateX(-50%); z-index: 60; display: flex; flex-direction: column; gap: 8px; align-items: center; }
.toast {
  background: rgba(12,30,50,.95); border: 1px solid rgba(var(--primary-rgb),.4); color: var(--text);
  border-radius: 999px; padding: 9px 20px; font-size: 13.5px; font-weight: 700;
  animation: pop .25s;
}
@keyframes pop { from { transform: scale(.7); opacity: 0; } to { transform: scale(1); opacity: 1; } }
.mini-sel {
  font-family: inherit; font-size: 11.5px; font-weight: 700; cursor: pointer;
  border: none; border-radius: 999px; padding: 5px 10px;
  background: rgba(var(--primary-rgb),.18); color: var(--text); outline: none;
}
.mini-sel option { color: #1f2d3d; }
.target-chip {
  font-weight: 700; font-size: 11px; cursor: pointer;
  background: rgba(255,217,61,.18); color: var(--warning);
  border: 1px solid rgba(255,217,61,.4); border-radius: 999px; padding: 2px 10px;
}
.d-act { display: flex; gap: 4px; margin-left: 8px; }

/* ---------- 亮色主题 ---------- */
body.light { background: linear-gradient(160deg, #e4edf7 0%, #d3e2f2 45%, #e9f1f9 100%); color: var(--border); }
body.light .sub, body.light .f-meta, body.light .up-item .sp, body.light .empty,
body.light .d-row .pl, body.light footer, body.light .qr-card .t { color: #64829e; }
body.light .pcname { background: rgba(0,0,0,.06); }
body.light .qr-card { background: rgba(255,255,255,.7); border-color: rgba(0,0,0,.08); }
body.light .card {
  background: linear-gradient(#ffffffee, #f8fbff) padding-box,
              linear-gradient(135deg, rgba(90,150,210,.5), rgba(160,120,220,.3)) border-box;
}
body.light .card h2 { color: var(--border); }
body.light .card:hover { box-shadow: 0 12px 34px rgba(60,100,160,.18); border-color: rgba(90,150,210,.5); }
body.light .f-row { background: rgba(0,0,0,.04); }
body.light .f-row:hover { background: rgba(0,0,0,.07); }
body.light .f-name { color: var(--border); }
body.light .f-ico { background: rgba(47,127,209,.12); }
body.light .icon-btn { background: rgba(0,0,0,.05); color: var(--border); }
body.light .icon-btn:hover { background: rgba(0,0,0,.1); }
body.light .btn { background: rgba(47,127,209,.14); color: var(--primary-hover); }
body.light .btn.danger { background: rgba(220,80,80,.1); color: #c05050; }
body.light #drop { border-color: rgba(47,127,209,.5); }
body.light #drop:hover, body.light #drop.over { background: rgba(47,127,209,.07); }
body.light #drop .t { color: var(--border); }
body.light #drop .s { color: #7d9ab5; }
body.light .up-item .bar { background: rgba(0,0,0,.1); }
body.light #msgs { background: rgba(0,0,0,.04); }
body.light .bubble.other { background: #e7edf5; color: var(--border); }
body.light .bubble.sys { background: rgba(47,127,209,.1); color: #4a7ba6; }
body.light .bubble.self { color: #fff; }
body.light .b-meta { color: inherit; opacity: .72; }
body.light #chat-in { background: rgba(255,255,255,.85); color: var(--border); border-color: rgba(0,0,0,.16); }
body.light .d-row { border-bottom-color: rgba(0,0,0,.08); }
body.light .toast { background: rgba(255,255,255,.96); color: var(--border); border-color: #a9cbe8; }
body.light #lock { background: rgba(225,238,250,.94); }
body.light #lock .t { color: var(--border); }
body.light #lock input { background: rgba(255,255,255,.9); color: var(--border); }
body.light .mini-sel { background: rgba(47,127,209,.14); color: var(--primary-hover); }
body.light .mini-sel option { color: var(--border); }
#uponly {
  margin: 0 0 14px; padding: 12px 16px; border-radius: 14px;
  background: linear-gradient(135deg, rgba(47,127,209,.30), rgba(77,163,255,.16));
  border: 1px solid rgba(var(--primary-rgb),.45); color: var(--text); font-size: 13px; line-height: 1.6;
}
/* 临时上传码进入时：只留「上传文件」那张卡（服务端同样只放行上传接口） */
body.upload-only .qr-card,
body.upload-only .grid > .card:not(:first-child) { display: none; }
#pubwarn {
  position: fixed; top: 0; left: 0; right: 0; z-index: 70;
  background: #b3261e; color: #fff; font-size: 12.5px; font-weight: 700;
  padding: 7px 14px; text-align: center;
}
.hidden { display: none !important; }

/* ---------- 炫酷动画 ---------- */
.orb {
  position: fixed; border-radius: 50%; filter: blur(90px); opacity: .32;
  z-index: 0; pointer-events: none; animation: drift 20s ease-in-out infinite alternate;
}
.orb.o1 { width: 440px; height: 440px; background: #1e88e5; top: -140px; left: -120px; }
.orb.o2 { width: 380px; height: 380px; background: #7c4dff; bottom: -140px; right: -100px; animation-delay: -8s; }
.orb.o3 { width: 300px; height: 300px; background: #00bcd4; top: 38%; left: 56%; animation-duration: 26s; animation-delay: -4s; }
@keyframes drift {
  from { transform: translate(0, 0) scale(1); }
  to { transform: translate(70px, 50px) scale(1.18); }
}
.wrap { position: relative; z-index: 1; }
h1 {
  background: linear-gradient(90deg, var(--primary), #ffffff, var(--primary));
  background-size: 200% 100%;
  -webkit-background-clip: text; background-clip: text; -webkit-text-fill-color: transparent;
  animation: shine 3.2s linear infinite;
}
@keyframes shine { to { background-position: -200% 0; } }
.logo { animation: bob 2.4s ease-in-out infinite; display: inline-block; }
@keyframes bob { 0%, 100% { transform: translateY(0) rotate(-4deg); } 50% { transform: translateY(-7px) rotate(5deg); } }
.card { animation: cardIn .5s cubic-bezier(.2,1,.4,1) backwards; transition: transform .18s, box-shadow .18s, border-color .18s; }
.grid .card:nth-child(1) { animation-delay: .05s; }
.grid .card:nth-child(2) { animation-delay: .13s; }
.grid .card:nth-child(3) { animation-delay: .21s; }
.grid .card:nth-child(4) { animation-delay: .29s; }
@keyframes cardIn { from { opacity: 0; transform: translateY(16px) scale(.98); } to { opacity: 1; transform: none; } }
.card:hover { transform: translateY(-3px); box-shadow: 0 12px 34px rgba(0,0,0,.32); border-color: rgba(var(--primary-rgb),.38); }
#drop.over { animation: pulse .55s infinite alternate; border-color: var(--primary); }
@keyframes pulse { from { box-shadow: 0 0 0 0 rgba(var(--primary-rgb),.32); } to { box-shadow: 0 0 0 14px rgba(var(--primary-rgb),0); } }
.up-item .bar i {
  background: linear-gradient(90deg, var(--primary), var(--primary), var(--primary));
  background-size: 200% 100%; animation: flow 1.1s linear infinite;
}
@keyframes flow { to { background-position: -200% 0; } }
.qr-wrap { position: relative; border-radius: 10px; overflow: hidden; }
.qr-wrap::after {
  content: ''; position: absolute; left: 5px; right: 5px; height: 3px; border-radius: 2px;
  background: linear-gradient(90deg, transparent, var(--primary), transparent);
  box-shadow: 0 0 10px var(--primary); animation: scan 2.4s ease-in-out infinite;
}
@keyframes scan { 0%, 100% { top: 8px; } 50% { top: calc(100% - 10px); } }
.f-row { transition: transform .15s, background .15s; }
.f-row:hover { transform: translateX(4px); background: rgba(255,255,255,.11); }
.btn:hover, .icon-btn:hover { box-shadow: 0 0 14px rgba(var(--primary-rgb),.35); }
.toast { animation: toastIn .32s cubic-bezier(.2,1.4,.4,1) both; }
@keyframes toastIn { from { transform: translateY(18px) scale(.8); opacity: 0; } to { transform: none; opacity: 1; } }
#toasts .toast { transition: opacity .3s; }
@media (prefers-reduced-motion: reduce) {
  * { animation: none !important; transition: none !important; }
}

/* ================= v2.4 视觉增强层（追加式，不改动上方既有规则） ================= */
:root {
  /* 命名缓动 —— 只用于 transform/opacity，保证 60fps */
  --ease-out: cubic-bezier(.22, 1, .36, 1);
  --ease-in-out: cubic-bezier(.65, 0, .35, 1);
  --ease-spring: cubic-bezier(.34, 1.32, .64, 1);
  --dur-fast: .16s;
  --dur: .28s;
  --dur-slow: .5s;
  /* 层级统一管理 */
  --z-sticky: 200;
  --z-overlay: 300;
  --z-modal: 400;
  --z-toast: 500;
  /* 光晕 */
  --glow-cyan: 0 0 0 1px rgba(var(--primary-rgb), .28), 0 8px 30px -8px rgba(77, 208, 225, .42);
  --glow-violet: 0 0 0 1px rgba(160, 130, 255, .26), 0 8px 30px -8px rgba(var(--accent-rgb), .42);
}
html, body { overflow-x: clip; }   /* 防横向滚动（用 clip 而非 hidden，避免截断键盘/滚动） */

/* 背景光斑增强：两层缓慢反向漂移，营造纵深 */
.orb { will-change: transform; }
.orb.o1 { animation-duration: 24s; }
.orb.o3 { animation-duration: 32s; animation-direction: alternate-reverse; }

/* 卡片：悬浮时发光描边（只动 transform/box-shadow，不动布局） */
.card {
  position: relative;
  transition: transform var(--dur) var(--ease-out),
              box-shadow var(--dur) var(--ease-out),
              border-color var(--dur) var(--ease-out);
}
.card::before {
  content: ''; position: absolute; inset: -1px; border-radius: inherit; pointer-events: none;
  background: linear-gradient(135deg, rgba(var(--primary-rgb),.4), transparent 42%, transparent 58%, rgba(var(--accent-rgb),.32));
  opacity: 0; transition: opacity var(--dur) var(--ease-out);
  -webkit-mask: linear-gradient(#000 0 0) content-box, linear-gradient(#000 0 0);
  -webkit-mask-composite: xor; mask-composite: exclude; padding: 1px;
}
.card:hover::before { opacity: 1; }
.card:hover { box-shadow: var(--glow-cyan); }

/* 按钮：涟漪 + 发光（涟漪用伪元素，不插 DOM） */
.btn, .icon-btn {
  position: relative; overflow: hidden;
  transition: transform var(--dur-fast) var(--ease-out),
              box-shadow var(--dur) var(--ease-out),
              filter var(--dur-fast) var(--ease-out);
}
.btn::after {
  content: ''; position: absolute; inset: 0; border-radius: inherit; pointer-events: none;
  background: radial-gradient(circle at 50% 120%, rgba(255,255,255,.5), transparent 68%);
  opacity: 0; transition: opacity var(--dur) var(--ease-out);
}
.btn:hover::after { opacity: .55; }
.btn:active { transform: scale(.955); }
.btn:focus-visible, .icon-btn:focus-visible, input:focus-visible, select:focus-visible {
  outline: 2px solid var(--primary); outline-offset: 2px;   /* 即时显示，不做动画 */
}

/* 上传区：悬停时虚线流动 */
#drop { position: relative; }
#drop::after {
  content: ''; position: absolute; inset: -2px; border-radius: 14px; pointer-events: none;
  background: conic-gradient(from 0deg, transparent, rgba(var(--primary-rgb),.55), transparent 32%);
  opacity: 0; transition: opacity var(--dur) var(--ease-out);
  -webkit-mask: linear-gradient(#000 0 0) content-box, linear-gradient(#000 0 0);
  -webkit-mask-composite: xor; mask-composite: exclude; padding: 2px;
  animation: spin 3.2s linear infinite;
}
#drop:hover::after, #drop.over::after { opacity: 1; }
@keyframes spin { to { transform: rotate(360deg); } }

/* 文件行：左侧高亮条滑入 */
.f-row { position: relative; }
.f-row::before {
  content: ''; position: absolute; left: 0; top: 50%; width: 3px; height: 0;
  border-radius: 2px; background: linear-gradient(180deg, var(--primary), var(--primary));
  transform: translateY(-50%); transition: height var(--dur) var(--ease-out);
}
.f-row:hover::before { height: 62%; }
.f-ico { transition: transform var(--dur) var(--ease-spring); }
.f-row:hover .f-ico { transform: scale(1.12) rotate(-4deg); }

/* 聊天气泡：弹入（仅 transform/opacity） */
.chat-row { animation: msgIn var(--dur) var(--ease-spring) both; }
@keyframes msgIn { from { opacity: 0; transform: translateY(8px) scale(.96); } to { opacity: 1; transform: none; } }

/* 设备在线圆点：呼吸光晕 */
.d-row .dot { animation: breathe 2.2s var(--ease-in-out) infinite; }
@keyframes breathe { 0%, 100% { opacity: .55; transform: scale(.9); } 50% { opacity: 1; transform: scale(1.15); } }

/* 二维码卡片：入场 + 悬浮微浮 */
.qr-card { transition: transform var(--dur) var(--ease-out), box-shadow var(--dur) var(--ease-out); }
.qr-card:hover { transform: translateY(-2px); box-shadow: var(--glow-cyan); }

/* 标题流光：加宽渐变带，更顺滑 */
h1 { background-size: 220% 100%; animation-duration: 4s; }

/* 空状态：缓慢呼吸，避免"死板" */
.empty { animation: fadePulse 3.4s var(--ease-in-out) infinite; }
@keyframes fadePulse { 0%, 100% { opacity: .62; } 50% { opacity: .92; } }

/* Toast 层级统一 */
#toasts { z-index: var(--z-toast); }

/* 降级：仅保留必要过渡，空间动效一律去掉 */
@media (prefers-reduced-motion: reduce) {
  .card::before, #drop::after, .btn::after { display: none; }
  .orb, .d-row .dot, .empty { animation: none !important; }
  .card:hover, .qr-card:hover, .f-row:hover { transform: none; }
  .f-row:hover .f-ico { transform: none; }
  .chat-row { animation: none; }
}

/* ── 皮肤选择器（色点是「皮肤样本」，属规范允许的固定色值）── */
.skins { display: flex; gap: 6px; margin-left: auto; align-items: center; }
.sk {
  width: 22px; height: 22px; border-radius: 50%;
  border: 2px solid var(--border); cursor: pointer;
  transition: transform var(--dur) var(--ease-spring), box-shadow var(--dur) var(--ease-out);
}
.sk:hover { transform: scale(1.15); }
.sk.on { border-color: var(--text); box-shadow: var(--glow); }
</style>
</head>
<body>
<div class="orb o1"></div>
<div class="orb o2"></div>
<div class="orb o3"></div>
<div id="lock" class="hidden">
  <div class="panel">
    <div class="t">🔒 输入连接码（见电脑控制台）</div>
    <input id="pin-in" inputmode="numeric" maxlength="8" placeholder="····" autocomplete="off">
    <div class="pin-hint" id="pin-hint">输入正确会自动进入</div>
    <div class="err" id="pin-err"></div>
    <button class="btn" id="pin-go">连 接</button>
  </div>
</div>
<div class="wrap">
  <header>
    <div class="logo">⚡</div>
    <div>
      <h1>飞传</h1>
      <div class="sub">局域网 · 免安装 · 设备互通</div>
    </div>
    <div class="pcname" id="pcname">💻 …</div>
    <div class="skins" id="skins" title="切换皮肤"></div>
  </header>

  <div class="qr-card">
    <div class="qr-wrap"><canvas id="qr" width="232" height="232"></canvas></div>
    <div class="t">
      <b>📱 手机扫码，直接连接</b><br>
      或在浏览器输入：<span class="u" id="myurl">…</span><br>
      <span style="color:#8fb4d4">同一 WiFi 内 <b>免密钥、免连接码</b>，扫码即用 · 免安装免登录</span>
    </div>
  </div>

  <div class="grid">
    <div class="card">
      <h2>📤 上传文件到电脑</h2>
      <div id="drop">
        <div class="big">📁⬆️</div>
        <div class="t">点击选择、拖入文件，或直接 Ctrl+V 粘贴</div>
        <div class="s">支持多选 / 整个文件夹 · 大文件自动流式传输 · 中断可续传</div>
      </div>
      <input type="file" id="file-in" multiple class="hidden">
      <input type="file" id="dir-in" webkitdirectory multiple class="hidden">
      <div class="row" style="margin-top:8px">
        <button class="btn" id="btn-dir">📂 选择整个文件夹上传</button>
      </div>
      <div id="ups"></div>
    </div>

    <div class="card">
      <h2>📥 共享文件夹
        <span class="act">
          <select id="clean-sel" class="mini-sel" title="自动清理旧文件">
            <option value="0">自动清理：关</option>
            <option value="1">保留 1 天</option>
            <option value="3">保留 3 天</option>
            <option value="7">保留 7 天</option>
            <option value="30">保留 30 天</option>
          </select>
          <button class="btn" id="btn-zip">📦 全部打包下载</button>
        </span>
      </h2>
      <div id="files"><div class="empty">加载中…</div></div>
    </div>

    <div class="card">
      <h2>💬 设备消息
        <span id="chat-target" class="hidden target-chip">　</span>
        <span style="font-weight:400;font-size:11px;color:#8fb4d4">点气泡即复制 · 保存 500 条</span>
      </h2>
      <div id="msgs"><div class="empty">发条消息试试 · 另一台设备立刻可见</div></div>
      <div class="chat-row">
        <button class="icon-btn" id="clip-send" title="把本机剪贴板内容直接发送">📋</button>
        <textarea id="chat-in" rows="1" placeholder="输入消息，回车发送…"></textarea>
        <button class="btn" id="chat-send">发送</button>
      </div>
    </div>

    <div class="card">
      <h2>🔗 在线设备</h2>
      <div id="devices"><div class="empty">检测中…</div></div>
      <div class="row" style="color:#8fb4d4;font-size:12px" id="disk"></div>
    </div>

  </div>

  <footer>
    提示：上传手机相册文件请保持屏幕常亮；无法连接时检查两台设备是否在同一网络、路由器是否开启了 AP 隔离。<br>
    关闭电脑上的本程序即停止共享 · 数据不出局域网
  </footer>
</div>
<div id="pubwarn" class="hidden">⚠ 正通过公网穿透访问且未开启连接码 —— 知道网址的任何人都能访问你的文件！建议在电脑端加 <b>--pin random</b> 参数</div>
<div id="uponly" class="hidden">📤 你是通过<b>临时上传码</b>进来的：现在<b>只能上传文件</b>（不能下载、删除或看消息），上传码过期即失效。</div>
<div id="toasts"></div>
<script>
'use strict';
/* ================= 基础 ================= */
const $ = (id) => document.getElementById(id);
const toast = (msg) => {
  const t = document.createElement('div');
  t.className = 'toast'; t.textContent = msg;
  $('toasts').appendChild(t);
  setTimeout(() => { t.style.opacity = '0'; t.style.transition = 'opacity .3s'; }, 2200);
  setTimeout(() => t.remove(), 2600);
};
const human = (n) => {
  if (n >= 1073741824) return (n / 1073741824).toFixed(2) + ' GB';
  if (n >= 1048576) return (n / 1048576).toFixed(1) + ' MB';
  if (n >= 1024) return (n / 1024).toFixed(1) + ' KB';
  return n + ' B';
};
/* 剪贴板写入：HTTP 非安全上下文（手机局域网访问）没有 navigator.clipboard，用 execCommand 回退 */
function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    return navigator.clipboard.writeText(text);
  }
  return new Promise((resolve, reject) => {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.cssText = 'position:fixed;top:-999px;left:-999px;opacity:0';
    document.body.appendChild(ta);
    ta.focus(); ta.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
    ta.remove();
    ok ? resolve() : reject(new Error('copy failed'));
  });
}
const iconOf = (name) => {
  const e = name.split('.').pop().toLowerCase();
  if (['jpg','jpeg','png','gif','webp','bmp','svg','ico'].includes(e)) return '🖼️';
  if (['mp4','mov','avi','mkv','webm'].includes(e)) return '🎬';
  if (['mp3','wav','m4a','flac','aac'].includes(e)) return '🎵';
  if (['zip','rar','7z','tar','gz'].includes(e)) return '📦';
  if (['pdf'].includes(e)) return '📕';
  if (['doc','docx','xls','xlsx','ppt','pptx','txt','md'].includes(e)) return '📄';
  if (['apk','exe','msi','dmg'].includes(e)) return '⚙️';
  return '📄';
};
async function api(path, opt) {
  const res = await fetch(path, opt);
  if (res.status === 401) { showLock(); throw new Error('need auth'); }
  return res.json();
}

/* ================= 锁屏 ================= */
let PIN_LEN = 4;            // 最短连接码长度（达到即开始尝试校验）
let PIN_MAX = 4;            // 最长连接码长度（达到才允许判定"输错"）
let PIN_COUNT = 1;          // 有效连接码个数（>1 时提示"任一个均可"）
let PIN_TTL = null;         // 随机码剩余秒数（null = 无随机码）
let pinTimer = null;        // 自动校验的防抖定时器

function fmtDur(sec) {
  if (!sec) return '永不过期';
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  if (h && m) return `${h} 小时 ${m} 分`;
  if (h) return `${h} 小时`;
  return `${m} 分钟`;
}
function pinHintBase() {
  let s = PIN_COUNT > 1
    ? `共 ${PIN_COUNT} 个连接码，输入任意一个即可自动进入`
    : '输入正确会自动进入';
  if (PIN_TTL !== null && PIN_TTL > 0) {
    s += ` · 随机码${fmtDur(PIN_TTL)}后失效`;
  }
  return s;
}
let pinBusy = false;        // 防止并发提交

function showLock() {
  $('lock').classList.remove('hidden');
  const h = $('pin-hint');
  if (h) h.textContent = pinHintBase();
  setTimeout(() => $('pin-in').focus(), 50);
}

function pinUnlock(msg) {
  $('pin-in').classList.remove('bad');
  $('pin-in').classList.add('ok');
  $('pin-err').textContent = '';
  $('pin-hint').textContent = '✅ 正确，正在进入…';
  setTimeout(() => {
    $('lock').classList.add('hidden');
    $('pin-in').classList.remove('ok');
    $('pin-hint').textContent = pinHintBase();
    if (msg) toast(msg);
    refreshAll();
    refreshMsgs();
  }, 320);
}

function pinReject(msg) {
  $('pin-in').classList.remove('ok');
  $('pin-in').classList.add('bad');
  $('pin-in').value = '';
  $('pin-err').textContent = msg || '连接码不对，请重新输入';
  $('pin-hint').textContent = '输错了不会自动进入 · 需手动点「连接」重试';
  const panel = document.querySelector('#lock .panel');
  if (panel) {
    panel.classList.remove('shake');
    void panel.offsetWidth;      // 重排以重启动画
    panel.classList.add('shake');
  }
  $('pin-in').focus();
}

async function tryPin(pin, silentFail) {
  if (pinBusy || !pin) return;
  pinBusy = true;
  try {
    const r = await fetch('/api/login', { method: 'POST', body: JSON.stringify({ pin }) });
    const j = await r.json();
    if (j.ok) {
      pinUnlock('已连接 ✅');
    } else if (silentFail) {
      // 多个码长度不一时，中途长度失败不算错（用户可能还要继续输入）
      $('pin-err').textContent = '';
      $('pin-in').classList.remove('bad');
    } else {
      pinReject(j.err || '连接码不对');
    }
  } catch (e) {
    if (!silentFail) $('pin-err').textContent = '网络异常，请手动点「连接」重试';
  } finally {
    pinBusy = false;
  }
}

/* 输入过程中实时校验：
   · 长度达到「最短码长」就开始尝试（可能有短码）
   · 长度达到「最长码长」才允许判定失败并提示
   · 中间长度失败时静默等待，不打断用户继续输入
   正确即自动进入；错误则清空+提示，绝不自动重试。 */
$('pin-in').addEventListener('input', () => {
  const v = $('pin-in').value.replace(/\D/g, '');
  if (v !== $('pin-in').value) $('pin-in').value = v;
  $('pin-in').classList.remove('bad');
  $('pin-err').textContent = '';
  if (pinTimer) { clearTimeout(pinTimer); pinTimer = null; }
  if (!v) {
    $('pin-hint').textContent = pinHintBase();
    return;
  }
  if (v.length >= PIN_LEN) {
    // 稍作停顿再校验，避免用户还在输入时误判
    const mayBeShort = v.length < PIN_MAX;
    pinTimer = setTimeout(() => { pinTimer = null; tryPin(v, mayBeShort); }, 180);
    if (mayBeShort) $('pin-hint').textContent = `已输入 ${v.length} 位，输对自动进入`;
  } else {
    $('pin-hint').textContent = `还需 ${PIN_LEN - v.length} 位，输对自动进入`;
  }
});

$('pin-go').addEventListener('click', () => {
  const pin = $('pin-in').value.trim();
  if (!pin) { $('pin-err').textContent = '请先输入连接码'; return; }
  if (pinTimer) { clearTimeout(pinTimer); pinTimer = null; }
  tryPin(pin, false);        // 手动点击时，失败就明确报错
});

$('pin-in').addEventListener('keydown', e => {
  if (e.key === 'Enter') {
    if (pinTimer) { clearTimeout(pinTimer); pinTimer = null; }
    $('pin-go').click();
  }
});

/* ================= 二维码（内置精简 QR 生成器，改编自 Project Nayuki qrcodegen，MIT） ================= */
const QR = (() => {
  const ECC = {
    fb: [-1, 10, 16, 26, 18, 24, 16, 18],
    nb: [-1, 1, 1, 1, 2, 2, 4, 4],
  };
  const rawModules = (v) => {
    let r = (16 * v + 128) * v + 64;
    if (v >= 2) { const n = Math.floor(v / 7) + 2; r -= (25 * n - 10) * n - 55; if (v >= 7) r -= 36; }
    return Math.floor(r / 8);
  };
  const dataCodewords = (v) => rawModules(v) - ECC.fb[v] * ECC.nb[v];
  function rsMul(x, y) {
    let z = 0;
    for (let i = 7; i >= 0; i--) { z = (z << 1) ^ ((z >>> 7) * 0x11D); z ^= ((y >>> i) & 1) * x; }
    return z & 0xFF;
  }
  function rsDivisor(deg) {
    const result = new Array(deg).fill(0);
    result[deg - 1] = 1;
    let root = 1;
    for (let i = 0; i < deg; i++) {
      for (let j = 0; j < deg; j++) {
        result[j] = rsMul(result[j], root);
        if (j + 1 < deg) result[j] ^= result[j + 1];
      }
      root = rsMul(root, 0x02);
    }
    return result;
  }
  function rsRemainder(data, divisor) {
    const result = new Array(divisor.length).fill(0);
    for (const b of data) {
      const factor = b ^ result.shift();
      result.push(0);
      divisor.forEach((cof, i) => { result[i] ^= rsMul(cof, factor); });
    }
    return result;
  }
  function encode(text) {
    const bytes = new TextEncoder().encode(text);
    let ver = 1;
    while (ver <= 6 && bytes.length + 2 > dataCodewords(ver)) ver++;
    if (ver > 6) return null;
    const capBits = dataCodewords(ver) * 8;
    const bb = [];
    const push = (val, len) => { for (let i = len - 1; i >= 0; i--) bb.push((val >>> i) & 1); };
    push(4, 4);
    push(bytes.length, 8);
    for (const b of bytes) push(b, 8);
    push(0, Math.min(4, capBits - bb.length));
    while (bb.length % 8) bb.push(0);
    const pads = [0xEC, 0x11];
    for (let i = 0; bb.length < capBits; i++) push(pads[i % 2], 8);
    const data = [];
    for (let i = 0; i < bb.length; i += 8) {
      let b = 0;
      for (let j = 0; j < 8; j++) b = (b << 1) | bb[i + j];
      data.push(b);
    }
    /* ECC + 交错（短块在前，长块多 1 个数据码字） */
    const nb = ECC.nb[ver], deg = ECC.fb[ver];
    const div = rsDivisor(deg);
    const dataTotal = data.length;
    const dataPerShort = Math.floor(dataTotal / nb);
    const numLong = dataTotal % nb;
    const numShort = nb - numLong;
    const blocks = [];
    for (let i = 0, k = 0; i < nb; i++) {
      const dLen = dataPerShort + (i >= numShort ? 1 : 0);
      const dat = data.slice(k, k + dLen);
      k += dLen;
      blocks.push({ dat, ecc: rsRemainder(dat, div) });
    }
    /* 自检：每块 数据+校验 除以生成多项式余数应为 0 */
    for (const blk of blocks) {
      const rem = rsRemainder(blk.dat.concat(blk.ecc), div);
      if (rem.some(v => v !== 0)) return null;
    }
    const cw = [];
    for (let i = 0; i < dataPerShort + 1; i++)
      for (let j = 0; j < nb; j++)
        if (i < dataPerShort + (j >= numShort ? 1 : 0)) cw.push(blocks[j].dat[i]);
    for (let i = 0; i < deg; i++)
      for (let j = 0; j < nb; j++) cw.push(blocks[j].ecc[i]);
    return { ver, cw, size: 17 + 4 * ver };
  }
  function build(text, mask) {
    const q = encode(text);
    if (!q) return null;
    const { cw, ver, size } = q;
    const modules = Array.from({ length: size }, () => new Array(size).fill(false));
    const fn = Array.from({ length: size }, () => new Array(size).fill(false));
    const setFn = (x, y, dark) => { modules[y][x] = dark; fn[y][x] = true; };
    const finder = (cx, cy) => {
      for (let dy = -4; dy <= 4; dy++)
        for (let dx = -4; dx <= 4; dx++) {
          const dist = Math.max(Math.abs(dx), Math.abs(dy));
          const x = cx + dx, y = cy + dy;
          if (x >= 0 && x < size && y >= 0 && y < size) setFn(x, y, dist !== 2 && dist !== 4);
        }
    };
    finder(3, 3); finder(size - 4, 3); finder(3, size - 4);
    for (let i = 8; i < size - 8; i++) {
      const dark = i % 2 === 0;
      if (!fn[6][i]) setFn(i, 6, dark);
      if (!fn[i][6]) setFn(6, i, dark);
    }
    const alignPos = (() => {
      if (ver === 1) return [];
      const numAlign = Math.floor(ver / 7) + 2;
      const step = Math.ceil((ver * 4 + 4) / (numAlign * 2 - 2)) * 2;
      const pos = [6];
      for (let p = size - 7; pos.length < numAlign; p -= step) pos.splice(1, 0, p);
      return pos;
    })();
    for (const ay of alignPos)
      for (const ax of alignPos) {
        if (fn[ay][ax]) continue;
        for (let dy = -2; dy <= 2; dy++)
          for (let dx = -2; dx <= 2; dx++)
            setFn(ax + dx, ay + dy, Math.max(Math.abs(dx), Math.abs(dy)) !== 1);
      }
    const drawFormat = (m) => {
      const data = (0 << 3) | m; /* ECC-M 格式位 = 00 */
      let rem = data;
      for (let i = 0; i < 10; i++) rem = (rem << 1) ^ ((rem >>> 9) * 0x537);
      const bits = ((data << 10) | rem) ^ 0x5412;
      const get = (i) => (bits >>> i) & 1;
      for (let i = 0; i <= 5; i++) setFn(8, i, get(i));
      setFn(8, 7, get(6));
      setFn(8, 8, get(7));
      setFn(7, 8, get(8));
      for (let i = 9; i < 15; i++) setFn(14 - i, 8, get(i));
      for (let i = 0; i < 8; i++) setFn(size - 1 - i, 8, get(i));
      for (let i = 8; i < 15; i++) setFn(8, size - 15 + i, get(i));
      setFn(8, size - 8, true);
    };
    drawFormat(mask);
    const maskOk = (m, x, y) => {
      switch (m) {
        case 0: return (x + y) % 2 === 0;
        case 1: return y % 2 === 0;
        case 2: return x % 3 === 0;
        case 3: return (x + y) % 3 === 0;
        case 4: return (Math.floor(x / 3) + Math.floor(y / 2)) % 2 === 0;
        case 5: return (x * y) % 2 + (x * y) % 3 === 0;
        case 6: return ((x * y) % 2 + (x * y) % 3) % 2 === 0;
        default: return ((x + y) % 2 + (x * y) % 3) % 2 === 0;
      }
    };
    let i = 0;
    for (let right = size - 1; right >= 1; right -= 2) {
      if (right === 6) right = 5;
      for (let vert = 0; vert < size; vert++)
        for (let j = 0; j < 2; j++) {
          const x = right - j;
          const upward = ((right + 1) & 2) === 0;
          const y = upward ? size - 1 - vert : vert;
          if (!fn[y][x]) {
            const dark = i < cw.length * 8 ? (((cw[i >>> 3] >>> (7 - (i & 7))) & 1) !== 0) : false;
            modules[y][x] = dark !== maskOk(mask, x, y); /* 剩余位同样参与掩码（与主流实现一致） */
            if (i < cw.length * 8) i++;
          }
        }
    }
    return { modules, size };
  }
  function penalty(modules, size) {
    let sum = 0;
    let dark = 0;
    for (let y = 0; y < size; y++) for (let x = 0; x < size; x++) if (modules[y][x]) dark++;
    sum += Math.floor(Math.abs(dark / (size * size) * 100 - 50) / 5) * 10;
    const runs = (get) => {
      let total = 0;
      for (let a = 0; a < size; a++) {
        let run = 1, prev = get(a, 0);
        for (let b = 1; b < size; b++) {
          const cur = get(a, b);
          if (cur === prev) { run++; if (run === 5) total += 3; else if (run > 5) total += 1; }
          else run = 1;
          prev = cur;
        }
      }
      return total;
    };
    sum += runs((a, b) => modules[a][b]);
    sum += runs((a, b) => modules[b][a]);
    for (let y = 0; y < size - 1; y++)
      for (let x = 0; x < size - 1; x++) {
        const v = modules[y][x];
        if (v === modules[y][x + 1] && v === modules[y + 1][x] && v === modules[y + 1][x + 1]) sum += 3;
      }
    const scanStr = (get) => {
      let total = 0;
      for (let a = 0; a < size; a++) {
        let s = '';
        for (let b = 0; b < size; b++) s += get(a, b) ? '1' : '0';
        if (s.includes('10111010000')) total += 40;
        if (s.includes('00001011101')) total += 40;
      }
      return total;
    };
    sum += scanStr((a, b) => modules[a][b]);
    sum += scanStr((a, b) => modules[b][a]);
    return sum;
  }
  function render(text, canvas) {
    let best = null, bestPen = Infinity;
    for (let m = 0; m < 8; m++) {
      const q = build(text, m);
      if (!q) return false;
      const p = penalty(q.modules, q.size);
      if (p < bestPen) { bestPen = p; best = q; }
    }
    const { modules, size } = best;
    const quiet = 4;
    const scale = Math.floor(canvas.width / (size + quiet * 2));
    const off = Math.floor((canvas.width - size * scale) / 2);
    const cx = canvas.getContext('2d');
    cx.fillStyle = '#fff';
    cx.fillRect(0, 0, canvas.width, canvas.height);
    cx.fillStyle = '#000';
    for (let y = 0; y < size; y++)
      for (let x = 0; x < size; x++)
        if (modules[y][x]) cx.fillRect(off + x * scale, off + y * scale, scale, scale);
    return true;
  }
  return { render, build };
})();

/* ================= 界面逻辑 ================= */
let myURL = '';
function initIdentity() {
  api('/api/session').then(s => {
    let mode;
    if (s.lanFree) mode = ' · 局域网免密钥';
    else if (s.pinOn) mode = ' · 已连接';
    else mode = ' · 免密模式';
    $('pcname').textContent = '💻 ' + s.name + mode;
    $('disk').textContent = '💾 电脑剩余空间 ' + s.freeGB + ' GB';
    // 通过「临时上传码」进来的访客：顶部提示 + 只留下上传卡片（服务端也只放行上传接口）
    if (s.uploadOnly) {
      $('uponly').classList.remove('hidden');
      document.body.classList.add('upload-only');
    }
    // 用服务端真实的连接码长度来驱动"输够几位就自动校验"
    if (s.pinLen > 0) {
      PIN_LEN = s.pinLen;
      PIN_MAX = s.pinMax || s.pinLen;
      const inp = $('pin-in');
      if (inp) inp.maxLength = Math.max(PIN_MAX, 8);
    }
    if (s.pinCount > 0) PIN_COUNT = s.pinCount;
    PIN_TTL = (s.pinTtl === undefined) ? null : s.pinTtl;
    const h = $('pin-hint');
    if (h) h.textContent = pinHintBase();
  }).catch(() => {});
}
function initUrls() {
  /* 二维码地址策略：
     · 本机打开 → 用局域网 IP（手机扫码即可连）
     · 局域网/公网访问 → 用当前地址，方便转发给别人
     局域网内**免密钥免连接码**，所以二维码编码【不带 ?key= 的纯地址】——
     扫了就能用，不必担心密钥泄露。 */
  api('/api/session').then(s => {
    const urls = s.urls || [];
    let here = s.here || location.origin;
    let h = '';
    try { h = new URL(here).hostname; } catch (e) {}
    const isLocal = h === '127.0.0.1' || h === 'localhost';
    const target = isLocal
      ? (urls.find(u => !u.includes('127.0.0.1')) || here)
      : here;
    myURL = target;
    $('myurl').textContent = target;
    $('myurl').title = [...urls, here].filter(Boolean).join(String.fromCharCode(10));
    const card = document.querySelector('.qr-card');
    if (card) card.style.display = '';        // 任何来源都显示二维码
    QR.render(target, $('qr'));
  }).catch(() => {
    myURL = location.origin;
    $('myurl').textContent = myURL;
    QR.render(myURL, $('qr'));
  });
}
function renderFiles(files) {
  const box = $('files');
  if (!files.length) {
    box.innerHTML = '<div class="empty">还没有文件 · 快从手机传点东西过来吧</div>';
    return;
  }
  box.innerHTML = '';
  for (const f of files) {
    const row = document.createElement('div');
    row.className = 'f-row';
    const dt = new Date(f.mtime * 1000);
    const hh = String(dt.getHours()).padStart(2, '0'), mm = String(dt.getMinutes()).padStart(2, '0');
    row.innerHTML = `<div class="f-ico">${iconOf(f.name)}</div>
      <div class="f-body"><div class="f-name" title="${esc(f.name)}">${esc(f.name)}</div>
      <div class="f-meta">${human(f.size)} · ${hh}:${mm}</div></div>
      <div class="f-act">
        <button class="icon-btn" title="下载">⬇</button>
        <button class="icon-btn" title="删除">🗑</button>
      </div>`;
    row.querySelector('.icon-btn').addEventListener('click', () => {
      location.href = '/api/download/' + encodeURIComponent(f.name) + '?dl=1';
    });
    row.querySelectorAll('.icon-btn')[1].addEventListener('click', async () => {
      if (!confirm('删除「' + f.name + '」？')) return;
      await api('/api/file/' + encodeURIComponent(f.name), { method: 'DELETE' });
      toast('已删除');
      refreshList();
    });
    /* 图片/媒体点击预览 */
    row.querySelector('.f-name').addEventListener('click', () => {
      window.open('/api/download/' + encodeURIComponent(f.name), '_blank');
    });
    box.appendChild(row);
  }
}
/* HTML 转义：凡是拼进 innerHTML 的服务端/用户数据都必须过它。
   （2026-10-09 修复：设备名此前只被"删除控制字符"，局域网内任意设备把名字改成
     `<svg onload=…>`，管理员（或他人）打开页面就会被以本页身份执行脚本。）*/
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g,
    c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function refreshList() {
  api('/api/list').then(j => renderFiles(j.files)).catch(() => {});
}
function refreshText() {} /* 已由消息功能取代 */
function refreshDevices() {
  api('/api/devices').then(j => {
    const box = $('devices');
    if (!j.devices.length) { box.innerHTML = '<div class="empty">暂无其他设备连接</div>'; return; }
    box.innerHTML = '';
    const icons = { iOS: '📱', Android: '🤖', Windows: '💻', Mac: '🖥️' };
    for (const d of j.devices) {
      const row = document.createElement('div');
      row.className = 'd-row';
      const dt = new Date(d.last * 1000);
      const disp = d.name || d.ip;
      row.innerHTML = `<div class="dot"></div><div class="ip">${esc(disp)}</div>
        <div style="color:#8fb4d4">${icons[d.plat] || '❓'} ${esc(d.plat)}</div>
        <div class="pl">${String(dt.getHours()).padStart(2, '0')}:${String(dt.getMinutes()).padStart(2, '0')} 活跃</div>
        <div class="d-act">
          <button class="icon-btn" title="定向发消息给这台设备">💬</button>
          <button class="icon-btn" title="重命名设备">✎</button>
        </div>`;
      const btns = row.querySelectorAll('.icon-btn');
      btns[0].addEventListener('click', () => {
        setTarget(d.ip, disp);
        toast('消息将发给 ' + disp + '，点消息卡顶部标签可取消');
      });
      btns[1].addEventListener('click', async () => {
        const name = prompt('设备名称（留空恢复默认）：', d.name || '');
        if (name === null) return;
        await api('/api/devices/name', { method: 'POST', body: JSON.stringify({ ip: d.ip, name }) });
        refreshDevices();
      });
      box.appendChild(row);
    }
  }).catch(() => {});
}
function refreshAll() { refreshList(); refreshText(); refreshDevices(); initIdentity(); }

/* 上传 */
$('drop').addEventListener('click', () => $('file-in').click());
$('file-in').addEventListener('change', e => { uploadFiles([...e.target.files]); e.target.value = ''; });
['dragover', 'dragenter'].forEach(ev => $('drop').addEventListener(ev, e => { e.preventDefault(); $('drop').classList.add('over'); }));
['dragleave', 'drop'].forEach(ev => $('drop').addEventListener(ev, e => { e.preventDefault(); $('drop').classList.remove('over'); }));
$('drop').addEventListener('drop', e => uploadFiles([...e.dataTransfer.files]));
function uploadFiles(files) {
  if (!files.length) return;
  for (const f of files) uploadOne(f);
}
function uploadOne(f, relPath) {
  const path = relPath || f.name;
  const q = encodeURIComponent(path).replace(/%2F/gi, '/');
  const item = document.createElement('div');
  item.className = 'up-item';
  item.innerHTML = `<div class="name"><span>${esc(path)}</span><span class="pct">0%</span></div>
    <div class="bar"><i></i></div><div class="sp">准备中…</div>`;
  $('ups').prepend(item);
  const setPct = (p) => {
    item.querySelector('.pct').textContent = p + '%';
    item.querySelector('.bar i').style.width = p + '%';
  };
  const retry = () => { item.remove(); uploadOne(f, path); };
  (async () => {
    /* 断点探测：服务器上已有多少字节就从哪里继续 */
    let start = 0;
    try {
      const pj = await (await fetch('/api/upload/probe/' + q)).json();
      /* 2026-10-09 修复：只有"服务器上这个半截文件是刚刚中断留下的"（5 分钟窗口）才续传。
         否则用户上传一个与共享目录里**同名但内容不同**的文件时（覆盖同名照片、重导出的报告），
         会把旧文件前半段 + 新文件后半段静默拼成一个损坏文件，界面还报"完成"。 */
      const fresh = pj.mtime && (Date.now() / 1000 - pj.mtime) < 300;
      if (pj.exists && pj.size > 0 && pj.size < f.size && fresh) {
        start = pj.size;
        item.querySelector('.sp').textContent = `检测到未完成传输，从 ${human(start)} 处续传…`;
      }
    } catch (e) { /* 探测失败按全新上传处理 */ }
    const t0 = performance.now();
    let lastLoaded = start, lastT = t0;
    await new Promise((resolve) => {
      const xhr = new XMLHttpRequest();
      xhr.open('PUT', '/api/upload/' + q);
      xhr.setRequestHeader('Upload-Offset', String(start));
      xhr.upload.onprogress = (e) => {
        const loaded = start + e.loaded;
        const pct = Math.min(100, Math.round(loaded / f.size * 100));
        setPct(pct);
        const now = performance.now();
        if (now - lastT > 300) {
          const speed = (e.loaded - lastLoaded) / ((now - lastT) / 1000);
          item.querySelector('.sp').textContent = human(speed) + '/s · 已传 ' + human(loaded) + ' / ' + human(f.size);
          lastLoaded = e.loaded; lastT = now;
        }
      };
      xhr.onload = () => {
        const secs = Math.max(0.05, (performance.now() - t0) / 1000);
        if (xhr.status === 200) {
          const j = JSON.parse(xhr.responseText);
          setPct(100);
          item.querySelector('.pct').textContent = '✅';
          item.querySelector('.sp').textContent = `完成 · 平均 ${human(f.size / secs)}/s`;
          toast('已收到：' + j.name);
          refreshList();
          setTimeout(() => item.remove(), 4000);
        } else if (xhr.status === 400) {
          /* 中断：文件已保留在服务器，点击该项即可续传 */
          setPct(Math.round(start / f.size * 100));
          item.querySelector('.pct').textContent = '⏸';
          item.querySelector('.sp').textContent = '中断了 · 点击此行从断点续传';
          item.style.cursor = 'pointer';
          item.addEventListener('click', retry, { once: true });
        } else {
          item.querySelector('.pct').textContent = '❌';
          item.querySelector('.sp').textContent = '失败：' + (xhr.responseText || xhr.status) + ' · 点击重试';
          item.style.cursor = 'pointer';
          item.addEventListener('click', retry, { once: true });
        }
        resolve();
      };
      xhr.onerror = () => {
        item.querySelector('.pct').textContent = '❌';
        item.querySelector('.sp').textContent = '网络错误 · 点击此行从断点续传';
        item.style.cursor = 'pointer';
        item.addEventListener('click', retry, { once: true });
        resolve();
      };
      xhr.send(start > 0 ? f.slice(start) : f);
    });
  })();
}

/* 消息 */
let lastMsgId = 0;
function renderMsgs(msgs) {
  const box = $('msgs');
  const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  const empty = box.querySelector('.empty');
  if (empty) empty.remove();
  let added = false;
  for (const m of msgs) {
    if (box.querySelector('[data-id="' + m.id + '"]')) continue;
    added = true;
    const b = document.createElement('div');
    const dt = new Date(m.ts * 1000);
    const hh = String(dt.getHours()).padStart(2, '0'), mm = String(dt.getMinutes()).padStart(2, '0');
    if (m.sys) {
      b.className = 'bubble sys';
      b.textContent = '📎 ' + m.text;
    } else {
      b.className = 'bubble ' + (m.self ? 'self' : 'other');
      b.title = '点击复制';
      const meta = document.createElement('div');
      meta.className = 'b-meta';
      const who = m.self ? '我' : (m.devName || m.plat);
      const toTxt = (m.to && m.to !== 'all') ? ` → ${m.to}` : '';
      meta.textContent = who + toTxt + ' · ' + hh + ':' + mm;
      const txt = document.createElement('div');
      txt.textContent = m.text;
      b.append(meta, txt);
      b.addEventListener('click', async () => {
        try { await copyText(m.text); toast('已复制到剪贴板'); }
        catch (e) { toast('复制失败，请长按气泡手动复制'); }
      });
    }
    b.dataset.id = m.id;
    box.appendChild(b);
  }
  if (added && nearBottom) box.scrollTop = box.scrollHeight;
  /* 后台时统计未读并闪烁标题 */
  const newUnread = msgs.filter(m => !m.self && !m.sys).length;
  if (newUnread && document.hidden) unread += newUnread;
}
let msgBusy = false;
function refreshMsgs() {
  if (msgBusy) return;
  msgBusy = true;
  api('/api/messages?after=' + lastMsgId).then(j => {
    if (j.msgs.length) {
      lastMsgId = j.msgs[j.msgs.length - 1].id;
      renderMsgs(j.msgs);
      /* 2026-10-09 修复：服务端每次最多给 80 条（after>0 时返回"之后最早的 80 条"）。
         一次拿满就说明还有积压，必须继续拉 —— 否则把游标直接跳到本批末条，
         中间那批消息会被**永久跳过**（批量上传几十个文件时就会撞上）。 */
      if (j.msgs.length >= 80) setTimeout(refreshMsgs, 0);
    }
  }).catch(() => {}).finally(() => { msgBusy = false; });
}
async function sendMsg(text) {
  text = (text || '').trim();
  if (!text) return;
  await api('/api/messages', { method: 'POST', body: JSON.stringify({ text, to: chatTarget || 'all' }) });
  refreshMsgs();
}
let chatTarget = null;
function setTarget(ip, name) {
  chatTarget = ip;
  const chip = $('chat-target');
  if (!ip) { chip.classList.add('hidden'); return; }
  chip.textContent = ` 发给：${name || ip} ✕ `;
  chip.classList.remove('hidden');
}
$('chat-target').addEventListener('click', () => setTarget(null));
$('chat-send').addEventListener('click', () => { sendMsg($('chat-in').value); $('chat-in').value = ''; });
$('chat-in').addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendMsg($('chat-in').value); $('chat-in').value = ''; }
});
$('clip-send').addEventListener('click', async () => {
  try {
    const text = await navigator.clipboard.readText();
    if (!text.trim()) { toast('剪贴板是空的'); return; }
    await sendMsg(text);
    toast('剪贴板已发送');
  } catch (e) { toast('无法读取剪贴板，请粘贴到输入框发送'); }
});

/* 打包下载 */
$('btn-zip').addEventListener('click', () => { location.href = '/api/zip'; });

/* ── 皮肤系统（UI Skin System v1.0）──
   6 套皮肤 = 6 个 html[data-skin] 变量块；这里只负责"选哪套"并存进 localStorage。
   注意：旧的 body.light 机制已停用（浅色由皮肤提供），避免两套机制打架。 */
const SKIN_LIST = [['qinglan', '青蓝', '#4f8cff'], ['mohei', '夜墨', '#6ea0ff'],
                   ['songlv', '松绿', '#10b981'], ['kongzi', '空紫', '#8b5cf6'],
                   ['xiaocheng', '霞橙', '#ef7016'], ['xuanqing', '玄青', '#2dd4bf']];
function applySkin(id) {
  document.documentElement.setAttribute('data-skin', id);
  try { localStorage.setItem('ft-skin', id); } catch (e) {}
  const m = document.querySelector('meta[name="theme-color"]');
  if (m) {
    const bg = getComputedStyle(document.documentElement).getPropertyValue('--bg').trim();
    if (bg) m.setAttribute('content', bg);
  }
  document.querySelectorAll('#skins .sk').forEach(
    el => el.classList.toggle('on', el.dataset.skin === id));
}
(function initSkins() {
  const box = document.getElementById('skins');
  if (!box) return;
  box.innerHTML = SKIN_LIST.map(([id, name, c]) =>
    `<div class="sk" data-skin="${id}" title="${name}" style="background:${c}"></div>`).join('');
  box.querySelectorAll('.sk').forEach(el => el.onclick = () => applySkin(el.dataset.skin));
  let saved = 'qinglan';
  try { saved = localStorage.getItem('ft-skin') || 'qinglan'; } catch (e) {}
  if (!SKIN_LIST.some(s => s[0] === saved)) saved = 'qinglan';
  applySkin(saved);
})();

/* Ctrl+V / 粘贴：文件直接上传，文本进消息框 */
document.addEventListener('paste', e => {
  if (!$('lock').classList.contains('hidden')) return;
  const cd = e.clipboardData;
  if (!cd) return;
  const files = [...(cd.items || [])].filter(it => it.kind === 'file').map(it => it.getAsFile()).filter(Boolean);
  if (files.length) {
    e.preventDefault();
    const named = files.map(f => f.name === 'image.png' ? new File([f], '截图_' + Date.now() + '.png', { type: f.type }) : f);
    uploadFiles(named);
    toast('已粘贴 ' + named.length + ' 个文件，开始上传');
    return;
  }
  const text = cd.getData('text');
  if (text && !['INPUT', 'TEXTAREA'].includes(document.activeElement.tagName)) {
    $('chat-in').value = text;
    $('chat-in').focus();
    toast('文字已粘贴到消息框，回车发送');
  }
});

/* 文件夹上传 */
$('btn-dir').addEventListener('click', () => $('dir-in').click());
$('dir-in').addEventListener('change', e => {
  const fs = [...e.target.files];
  uploadFiles(fs.map(f => new File([f], f.webkitRelativePath || f.name, { type: f.type })));
  e.target.value = '';
});

/* 标题闪烁提醒 */
let unread = 0;
const baseTitle = document.title;
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) { unread = 0; document.title = baseTitle; }
});
setInterval(() => {
  if (unread > 0 && document.hidden) {
    flashOn = !flashOn;
    document.title = (flashOn ? `(${unread} 条新消息) ` : '') + baseTitle;
  }
}, 900);
let flashOn = false;

/* 自动清理设置 */
const cleanSel = $('clean-sel');
api('/api/settings').then(j => { cleanSel.value = String((j.settings || {}).autocleanDays || 0); }).catch(() => {});
cleanSel.addEventListener('change', async () => {
  await api('/api/settings', { method: 'POST', body: JSON.stringify({ autocleanDays: +cleanSel.value }) });
  toast('自动清理已设置');
});

/* PWA（仅安全上下文可注册：HTTPS / localhost；HTTP 局域网下浏览器不允许，自动跳过） */
if ('serviceWorker' in navigator && window.isSecureContext) {
  navigator.serviceWorker.register('/sw.js').then(reg => {
    reg.update();                       // 每次打开都检查是否有新版
    reg.addEventListener('updatefound', () => {
      const nw = reg.installing;
      if (!nw) return;
      nw.addEventListener('statechange', () => {
        if (nw.state === 'installed' && navigator.serviceWorker.controller) {
          // 有新版本已就绪：自动重载一次，避免用户停留在旧界面
          nw.postMessage && nw.postMessage({ type: 'skip-waiting' });
          location.reload();
        }
      });
    });
  }).catch(() => {});
}

/* 内网穿透已移至管理后台（/admin）——主站不再提供穿透控制入口 */

/* 轮询 */
initUrls();
api('/api/session').then(s => {
  refreshAll(); refreshMsgs();
  if (s.publicWarn) $('pubwarn').classList.remove('hidden');
}).catch(() => {});
setInterval(refreshAll, 3000);
setInterval(refreshMsgs, 2000);
</script>
</body>
</html>'''


# ================= 管理员后台页面（内置） =================
ADMIN_HTML = r'''<!DOCTYPE html>
<html lang="zh-CN" data-skin="qinglan">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>飞传 · 管理后台</title>
<link rel="icon" href="/favicon.ico">
<style>/*__SKIN__*/
* { margin:0; padding:0; box-sizing:border-box; }
body {
  font-family:"Microsoft YaHei","PingFang SC",sans-serif; min-height:100vh;
  background:linear-gradient(160deg,var(--card-2) 0%,var(--bg) 50%,var(--card-2) 100%);
  color:var(--text); padding:18px 16px 48px;
}
.wrap { max-width:1180px; margin:0 auto; }
header { display:flex; align-items:center; gap:12px; flex-wrap:wrap; margin-bottom:18px; }
h1 { font-size:22px; letter-spacing:1px;
     background:linear-gradient(90deg,var(--primary),#fff,var(--primary));
     background-size:200% 100%; -webkit-background-clip:text; background-clip:text;
     -webkit-text-fill-color:transparent; animation:shine 3.2s linear infinite; }
@keyframes shine { to { background-position:-200% 0; } }
.tag { background:rgba(var(--primary-rgb),.15); border:1px solid rgba(var(--primary-rgb),.35);
       border-radius:999px; padding:4px 12px; font-size:12px; color:var(--text-sec); }
.spacer { margin-left:auto; }
.grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(280px,1fr)); gap:14px; }
.card { border:1px solid transparent; border-radius:16px; padding:16px;
  background:linear-gradient(rgba(20,48,78,.75),rgba(16,40,66,.8)) padding-box,
             linear-gradient(135deg,rgba(var(--primary-rgb),.5),rgba(var(--accent-rgb),.25) 50%,rgba(var(--primary-rgb),.2)) border-box; }
.card h2 { font-size:15px; color:var(--text); margin-bottom:12px; display:flex; align-items:center; gap:6px; }
.card h2 .spacer { margin-left:auto; }
.stat { display:flex; gap:10px; flex-wrap:wrap; }
.stat .item { flex:1 1 90px; background:rgba(255,255,255,.06); border-radius:12px; padding:10px 12px; }
.stat .k { font-size:11.5px; color:var(--text-sec); }
.stat .v { font-size:19px; font-weight:800; color:var(--primary); margin-top:3px; word-break:break-all; }
.btn { border:none; font-family:inherit; font-weight:700; font-size:12.5px; cursor:pointer;
  background:rgba(var(--primary-rgb),.18); color:var(--text); border-radius:999px; padding:6px 14px; transition:transform .08s; }
.btn:hover { filter:brightness(1.15); }
.btn:active { transform:scale(.95); }
.btn.danger { background:rgba(255,120,120,.2); color:var(--danger); }
.btn.ok { background:linear-gradient(135deg,var(--primary),var(--primary-hover)); color:#fff; }
.btn:disabled { opacity:.45; cursor:not-allowed; }
input,select { font-family:inherit; font-size:13px; background:rgba(0,0,0,.3); color:#fff;
  border:1.5px solid rgba(var(--primary-rgb),.35); border-radius:10px; padding:8px 11px; outline:none; }
input:focus,select:focus { border-color:var(--primary); }
.row { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
.row > label { display:flex; flex-direction:column; gap:4px; font-size:11.5px; color:var(--text-sec); }
table { width:100%; border-collapse:collapse; font-size:12.5px; }
th { text-align:left; color:var(--text-sec); font-weight:600; padding:8px 6px; border-bottom:1px solid rgba(255,255,255,.12); }
td { padding:8px 6px; border-bottom:1px solid rgba(255,255,255,.07); word-break:break-all; }
tr:hover td { background:rgba(var(--primary-rgb),.06); }
.scroll { max-height:420px; overflow:auto; }
.empty { text-align:center; color:var(--text-sec); padding:22px 0; font-size:13px; }
.pill { display:inline-block; border-radius:999px; padding:2px 9px; font-size:11px; font-weight:700; }
.pill.on { background:rgba(126,217,87,.2); color:var(--success); }
.pill.off { background:rgba(255,120,120,.18); color:var(--danger); }
#toasts { position:fixed; bottom:18px; left:50%; transform:translateX(-50%); z-index:60;
  display:flex; flex-direction:column; gap:8px; align-items:center; }
.toast { background:rgba(12,30,50,.96); border:1px solid rgba(var(--primary-rgb),.4); color:var(--text);
  border-radius:999px; padding:9px 20px; font-size:13.5px; font-weight:700; animation:pop .25s; }
@keyframes pop { from{transform:scale(.7);opacity:0} to{transform:scale(1);opacity:1} }
#login { position:fixed; inset:0; background:rgba(8,20,34,.95); backdrop-filter:blur(6px);
  display:flex; align-items:center; justify-content:center; z-index:50; }
#login .panel { text-align:center; }
#login .t { font-size:17px; margin-bottom:16px; }
#login input { width:220px; text-align:center; font-size:15px; }
.hidden { display:none !important; }
.mono { font-family:Consolas,Menlo,monospace; font-size:11.5px; color:var(--text-sec); }

/* ================= v2.4 视觉增强层（追加式，不改动上方既有规则） ================= */
:root {
  --ease-out: cubic-bezier(.22, 1, .36, 1);
  --ease-spring: cubic-bezier(.34, 1.32, .64, 1);
  --dur-fast: .16s;
  --dur: .28s;
  --glow-cyan: 0 0 0 1px rgba(var(--primary-rgb),.28), 0 8px 30px -8px rgba(77,208,225,.42);
}
html, body { overflow-x: clip; }

/* 卡片：入场 + 悬浮发光描边（只动 transform/box-shadow） */
.card {
  position: relative;
  animation: adminCardIn .4s var(--ease-out) backwards;
  transition: transform var(--dur) var(--ease-out),
              box-shadow var(--dur) var(--ease-out),
              border-color var(--dur) var(--ease-out);
}
@keyframes adminCardIn { from { opacity: 0; transform: translateY(12px); } to { opacity: 1; transform: none; } }
.grid > .card:nth-child(1) { animation-delay: .04s; }
.grid > .card:nth-child(2) { animation-delay: .1s; }
.grid > .card:nth-child(3) { animation-delay: .16s; }
.grid > .card:nth-child(4) { animation-delay: .22s; }
.card::before {
  content:''; position:absolute; inset:-1px; border-radius:inherit; pointer-events:none;
  background:linear-gradient(135deg, rgba(var(--primary-rgb),.42), transparent 45%, transparent 55%, rgba(var(--accent-rgb),.34));
  opacity:0; transition:opacity var(--dur) var(--ease-out);
  -webkit-mask:linear-gradient(#000 0 0) content-box, linear-gradient(#000 0 0);
  -webkit-mask-composite:xor; mask-composite:exclude; padding:1px;
}
.card:hover::before { opacity:1; }
.card:hover { transform: translateY(-2px); box-shadow: var(--glow-cyan); }

/* 统计块：数值呼吸 + 悬浮上浮 */
.stat .item { transition: transform var(--dur) var(--ease-out), background var(--dur) var(--ease-out); }
.stat .item:hover { transform: translateY(-3px); background: rgba(var(--primary-rgb),.12); }
.stat .v { animation: numIn .45s var(--ease-spring) both; }
@keyframes numIn { from { opacity: 0; transform: translateY(6px) scale(.94); } to { opacity: 1; transform: none; } }

/* 按钮：发光 + 按压反馈 */
.btn {
  position: relative; overflow: hidden;
  transition: transform var(--dur-fast) var(--ease-out),
              box-shadow var(--dur) var(--ease-out),
              filter var(--dur-fast) var(--ease-out);
}
.btn::after {
  content:''; position:absolute; inset:0; border-radius:inherit; pointer-events:none;
  background:radial-gradient(circle at 50% 120%, rgba(255,255,255,.5), transparent 68%);
  opacity:0; transition:opacity var(--dur) var(--ease-out);
}
.btn:hover::after { opacity:.5; }
.btn:active { transform: scale(.96); }
.btn:focus-visible, input:focus-visible, select:focus-visible {
  outline:2px solid var(--primary); outline-offset:2px;
}

/* 表格行：高亮滑入 */
table tbody tr { transition: background var(--dur-fast) var(--ease-out); }
table tbody tr:hover td { background: rgba(var(--primary-rgb),.09); }

/* 状态徽章：在线呼吸 */
.pill.on { animation: pillBreathe 2.4s var(--ease-in-out) infinite; }
@keyframes pillBreathe { 0%,100% { box-shadow: 0 0 0 0 rgba(126,217,87,.32); } 50% { box-shadow: 0 0 0 5px rgba(126,217,87,0); } }

/* 登录面板：入场 */
#login .panel { animation: loginIn .5s var(--ease-spring) both; }
@keyframes loginIn { from { opacity:0; transform: translateY(18px) scale(.96); } to { opacity:1; transform:none; } }

/* 进度/日志区滚动条美化 */
.scroll::-webkit-scrollbar { width:8px; height:8px; }
.scroll::-webkit-scrollbar-thumb { background:rgba(var(--primary-rgb),.28); border-radius:4px; }
.scroll::-webkit-scrollbar-thumb:hover { background:rgba(var(--primary-rgb),.45); }
.scroll::-webkit-scrollbar-track { background:transparent; }

/* 空状态呼吸 */
.empty { animation: fadePulse 3.4s var(--ease-in-out) infinite; }
@keyframes fadePulse { 0%,100% { opacity:.62; } 50% { opacity:.92; } }

/* 降级 */
@media (prefers-reduced-motion: reduce) {
  .card, .stat .v, #login .panel, .empty, .pill.on { animation: none !important; }
  .card::before, .btn::after { display: none; }
  .card:hover, .stat .item:hover, .btn:active { transform: none; }
}
</style>
</head>
<body>

<div id="login">
  <div class="panel">
    <div class="t">🔐 飞传管理后台</div>
    <input id="pw" type="password" placeholder="管理员密码" autocomplete="current-password">
    <div class="mono" id="login-err" style="color:#ffb3b3;min-height:18px;margin-top:10px"></div>
    <button class="btn ok" id="login-go" style="width:220px;margin-top:6px">登 录</button>
    <div class="mono" style="margin-top:14px;color:#6f9cc0">密码见电脑控制台首次启动时的提示</div>
  </div>
</div>

<div class="wrap hidden" id="main">
  <header>
    <div style="font-size:26px">⚡</div>
    <h1>飞传 · 管理后台</h1>
    <span class="tag" id="pcname">—</span>
    <span class="spacer"></span>
    <span class="tag" id="clock">—</span>
    <button class="btn" id="btn-refresh">🔄 刷新</button>
    <button class="btn danger" id="btn-logout">退出</button>
  </header>

  <div class="grid" style="margin-bottom:14px">
    <div class="card">
      <h2>📊 运行总览</h2>
      <div class="stat" id="stat"></div>
    </div>
    <div class="card">
      <h2>🌐 内网穿透</h2>
      <div class="stat" id="stat-frp"></div>
      <div class="row" style="margin-top:12px">
        <button class="btn ok" id="frp-start">▶ 启动穿透</button>
        <button class="btn danger" id="frp-stop">⏹ 停止</button>
      </div>
      <div class="mono scroll" id="frp-log" style="margin-top:10px;max-height:120px;white-space:pre-wrap"></div>
    </div>
  </div>

  <div class="grid" style="margin-bottom:14px">
    <div class="card">
      <h2>🔑 连接码</h2>
      <div class="scroll" id="pins" style="max-height:170px"></div>
      <div class="row" style="margin-top:10px">
        <input id="new-pin" placeholder="新连接码（留空=随机）" style="width:170px" inputmode="numeric">
        <button class="btn ok" id="pin-add">＋ 添加</button>
        <button class="btn" id="pin-roll">🔄 换随机码</button>
      </div>
      <div class="row" style="margin-top:8px">
        <label>随机码有效期<select id="ttl-sel">
          <option value="600">10 分钟</option>
          <option value="1800">30 分钟</option>
          <option value="3600">1 小时</option>
          <option value="10800">3 小时</option>
          <option value="0">永不过期</option>
        </select></label>
        <button class="btn" id="ttl-set">应用</button>
      </div>
    </div>
    <div class="card">
      <h2>⚙️ 设置</h2>
      <div class="row">
        <label>自动清理<select id="clean-sel">
          <option value="0">关闭</option><option value="1">1 天</option>
          <option value="3">3 天</option><option value="7">7 天</option><option value="30">30 天</option>
        </select></label>
        <button class="btn" id="clean-set">应用</button>
      </div>
      <div class="row" style="margin-top:12px">
        <input id="host-in" placeholder="信任域名（如 frp.example.com）" style="width:230px">
        <button class="btn" id="host-add">＋ 添加</button>
      </div>
      <div class="mono" id="hosts" style="margin-top:10px"></div>
    </div>
  </div>

  <div class="card" style="margin-bottom:14px">
    <h2>📁 文件管理 <span class="spacer"></span>
      <span class="tag" id="files-count">—</span>
      <button class="btn danger" id="files-clear" style="margin-left:8px">🗑 清空共享目录</button>
    </h2>
    <div class="scroll"><table id="files-tb"><tbody></tbody></table></div>
  </div>

  <div class="grid" style="margin-bottom:14px">
    <div class="card">
      <h2>💬 消息记录 <span class="spacer"></span>
        <button class="btn danger" id="msgs-clear">清空</button>
      </h2>
      <div class="scroll" id="msgs" style="max-height:260px"></div>
      <div class="row" style="margin-top:10px">
        <input id="bc-in" placeholder="发送系统播报…" style="flex:1;min-width:150px">
        <button class="btn ok" id="bc-go">播报</button>
      </div>
    </div>
    <div class="card">
      <h2>📜 传输动态 <span class="spacer"></span>
        <button class="btn danger" id="log-clear">清空</button>
      </h2>
      <div class="scroll mono" id="logs" style="max-height:300px;white-space:pre-wrap"></div>
    </div>
  </div>

  <div class="card" style="margin-bottom:14px">
    <h2>🛡 接入限流 <span class="spacer"></span>
      <span class="tag" id="rate-state">—</span>
      <button class="btn" id="rate-reset" style="margin-left:8px">🔓 解除全部锁定</button>
    </h2>
    <div class="stat" id="stat-rate"></div>
    <div class="row" style="margin-top:12px">
      <label>单IP失败次数<input id="lim-fail" type="number" min="0" style="width:80px"></label>
      <label>锁定时长(分)<input id="lim-lock" type="number" min="1" style="width:80px"></label>
      <label>单IP每小时<input id="lim-ip" type="number" min="0" style="width:80px"></label>
      <label>全局每小时<input id="lim-all" type="number" min="0" style="width:80px"></label>
      <label>同时在线上限<input id="lim-dev" type="number" min="0" style="width:80px"></label>
      <button class="btn ok" id="lim-save">保存</button>
    </div>
    <div class="mono" style="margin-top:8px;color:#6f9cc0">
      0 = 该项不限制；本机 127.0.0.1 永不受限。改完立即生效并持久化。
    </div>
    <div class="mono scroll" id="rate-locked" style="margin-top:10px;max-height:80px"></div>
  </div>

  <div class="grid">
    <div class="card">
      <h2>📱 在线设备 <span class="spacer"></span>
        <button class="btn danger" id="dev-kick">踢出全部会话</button>
      </h2>
      <div class="scroll"><table id="dev-tb"><tbody></tbody></table></div>
    </div>
    <div class="card">
      <h2>🛡 安全</h2>
      <div class="stat" id="stat-sec"></div>
      <div class="row" style="margin-top:12px">
        <input id="old-pw" type="password" placeholder="当前密码" style="width:130px">
        <input id="new-pw" type="password" placeholder="新密码（≥6位）" style="width:150px">
        <button class="btn ok" id="pw-set">修改密码</button>
      </div>
      <div class="mono" style="margin-top:10px;color:#6f9cc0">
        管理后台仅限局域网/本机访问；公网（穿透）来源会被拒绝。
      </div>
    </div>
  </div>
</div>

<div id="toasts"></div>

<script>
const $ = s => document.querySelector(s);
function toast(t) {
  const d = document.createElement('div');
  d.className = 'toast'; d.textContent = t;
  $('#toasts').appendChild(d);
  setTimeout(() => d.remove(), 2600);
}
async function api(path, opt) {
  const r = await fetch('/api/admin' + path, Object.assign({ headers: {'Content-Type':'application/json'} }, opt || {}));
  if (r.status === 401 || r.status === 403) {
    const j = await r.json().catch(() => ({}));
    if (j.needAdmin) { showLogin(); throw new Error('need admin'); }
    throw new Error(j.err || ('HTTP ' + r.status));
  }
  if (!r.ok) {
    const j = await r.json().catch(() => ({}));
    throw new Error(j.err || ('HTTP ' + r.status));
  }
  return r.json();
}
function showLogin() { $('#login').classList.remove('hidden'); $('#main').classList.add('hidden'); }
function showMain() { $('#login').classList.add('hidden'); $('#main').classList.remove('hidden'); refreshAll(); }

/* ---------- 登录 ---------- */
$('#login-go').onclick = doLogin;
$('#pw').addEventListener('keydown', e => { if (e.key === 'Enter') doLogin(); });
async function doLogin() {
  const pw = $('#pw').value;
  if (!pw) return;
  $('#login-err').textContent = '';
  try {
    const r = await fetch('/api/admin/login', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({ password: pw })
    });
    const j = await r.json();
    if (j.ok) { $('#pw').value = ''; showMain(); toast('已登录'); }
    else { $('#login-err').textContent = j.err || '密码不对'; }
  } catch (e) { $('#login-err').textContent = '网络异常'; }
}
$('#btn-logout').onclick = async () => {
  try { await api('/logout', { method:'POST', body:'{}' }); } catch (e) {}
  showLogin();
};

/* ---------- 总览 ---------- */
function fmtSize(n) {
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n/1024).toFixed(1) + ' KB';
  if (n < 1073741824) return (n/1048576).toFixed(1) + ' MB';
  return (n/1073741824).toFixed(2) + ' GB';
}
function fmtTime(ts) {
  const d = new Date(ts * 1000);
  const p = n => String(n).padStart(2,'0');
  return `${d.getMonth()+1}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
function fmtDur(s) {
  if (!s) return '—';
  const d = Math.floor(s/86400), h = Math.floor(s%86400/3600), m = Math.floor(s%3600/60);
  if (d) return d + ' 天 ' + h + ' 小时';
  if (h) return h + ' 小时 ' + m + ' 分';
  return m + ' 分';
}
async function refreshAll() {
  try {
    const j = await api('/overview');
    $('#pcname').textContent = '💻 ' + j.name + ' · 端口 ' + j.port;
    $('#clock').textContent = '⏱ 已运行 ' + fmtDur(j.uptime);
    const st = [
      ['共享文件', j.fileCount + ' 个'],
      ['占用空间', fmtSize(j.fileBytes)],
      ['磁盘剩余', j.freeGB + ' GB'],
      ['在线设备', j.deviceCount + ' 台'],
      ['消息条数', j.msgCount],
      ['动态条数', j.histCount],
    ];
    if (j.banned && j.banned.length) st.push(['封禁 IP', j.banned.length]);
    $('#stat').innerHTML = st.map(([k,v]) =>
      `<div class="item"><div class="k">${k}</div><div class="v">${v}</div></div>`).join('');

    const f = j.frp || {};
    $('#stat-frp').innerHTML = [
      ['状态', f.running ? '<span class="pill on">运行中</span>' : '<span class="pill off">未运行</span>'],
      ['地址', f.running ? (f.remoteHost + ':' + f.remotePort) : '—'],
      ['版本', f.version || '—'],
    ].map(([k,v]) => `<div class="item"><div class="k">${k}</div><div class="v" style="font-size:14px">${v}</div></div>`).join('');
    const sel = $('#ttl-sel');
    if (sel && j.pinTtlMax !== undefined) sel.value = String(j.pinTtlMax);
    const cs = $('#clean-sel');
    if (cs && j.autocleanDays !== undefined) cs.value = String(j.autocleanDays);

    $('#stat-sec').innerHTML = [
      ['管理员', j.adminUser || 'admin'],
      ['上次登录', j.lastLogin ? fmtTime(j.lastLogin) : '首次'],
      ['会话数', j.adminSessions],
    ].map(([k,v]) => `<div class="item"><div class="k">${k}</div><div class="v" style="font-size:14px">${v}</div></div>`).join('');
  } catch (e) { if (!/need admin/.test(e.message)) toast('加载失败：' + e.message); }
}

/* ---------- 连接码 ---------- */
async function refreshPins() {
  const j = await api('/pins');
  const box = $('#pins');
  if (!j.list.length) { box.innerHTML = '<div class="empty">未设置连接码（局域网内仍可免密钥访问）</div>'; return; }
  box.innerHTML = '<table><tbody>' + j.list.map(p => {
    const tag = p.custom ? '<span class="pill on">自定义·永久</span>' : '<span class="pill off">随机</span>';
    const left = p.left === null ? '' : ' · 剩 ' + fmtDur(p.left);
    return `<tr><td class="mono" style="font-size:15px;font-weight:700">${p.code}</td>
      <td>${tag}${left}</td>
      <td style="text-align:right"><button class="btn danger" data-del="${p.code}">删除</button></td></tr>`;
  }).join('') + '</tbody></table>';
  box.querySelectorAll('[data-del]').forEach(b => {
    b.onclick = async () => {
      try { await api('/pins/remove', { method:'POST', body: JSON.stringify({ code: b.dataset.del }) });
            toast('已删除'); refreshPins(); } catch (e) { toast('失败：' + e.message); }
    };
  });
}
$('#pin-add').onclick = async () => {
  const v = $('#new-pin').value.trim();
  try {
    const j = await api('/pins/add', { method:'POST', body: JSON.stringify({ code: v }) });
    toast(j.msg || '已添加'); $('#new-pin').value = ''; refreshPins();
  } catch (e) { toast('失败：' + e.message); }
};
$('#pin-roll').onclick = async () => {
  try { const j = await api('/pins/roll', { method:'POST', body:'{}' });
        toast(j.msg || '已更换'); refreshPins(); } catch (e) { toast('失败：' + e.message); }
};
$('#ttl-set').onclick = async () => {
  try { await api('/pins/ttl', { method:'POST', body: JSON.stringify({ ttl: +$('#ttl-sel').value }) });
        toast('已应用'); refreshPins(); } catch (e) { toast('失败：' + e.message); }
};

/* ---------- 文件 ---------- */
/* HTML 转义（同主页面）：管理后台也用 innerHTML 拼服务端数据 */
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g,
    c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
async function refreshFiles() {
  const j = await api('/files');
  $('#files-count').textContent = j.files.length + ' 个 · ' + fmtSize(j.total);
  const tb = $('#files-tb').querySelector('tbody');
  if (!j.files.length) { tb.innerHTML = '<tr><td class="empty">共享目录为空</td></tr>'; return; }
  tb.innerHTML = j.files.map(f => `<tr>
    <td>${esc(f.name)}</td>
    <td style="white-space:nowrap">${fmtSize(f.size)}</td>
    <td style="white-space:nowrap">${fmtTime(f.mtime)}</td>
    <td style="text-align:right;white-space:nowrap">
      <button class="btn" data-dl="${encodeURIComponent(f.name)}">下载</button>
      <button class="btn" data-rn="${encodeURIComponent(f.name)}">改名</button>
      <button class="btn danger" data-rm="${encodeURIComponent(f.name)}">删除</button>
    </td></tr>`).join('');
  tb.querySelectorAll('[data-dl]').forEach(b => b.onclick = () =>
    window.open('/api/download/' + b.dataset.dl + '?dl=1', '_blank'));
  tb.querySelectorAll('[data-rn]').forEach(b => b.onclick = async () => {
    const old = decodeURIComponent(b.dataset.rn);
    const nv = prompt('重命名为：', old);
    if (!nv || nv === old) return;
    try { await api('/files/rename', { method:'POST', body: JSON.stringify({ from: old, to: nv }) });
          toast('已改名'); refreshFiles(); } catch (e) { toast('失败：' + e.message); }
  });
  tb.querySelectorAll('[data-rm]').forEach(b => b.onclick = async () => {
    const nm = decodeURIComponent(b.dataset.rm);
    if (!confirm('删除「' + nm + '」？')) return;
    try { await api('/files/remove', { method:'POST', body: JSON.stringify({ name: nm }) });
          toast('已删除'); refreshFiles(); } catch (e) { toast('失败：' + e.message); }
  });
}
$('#files-clear').onclick = async () => {
  if (!confirm('确定清空共享目录里的全部文件？此操作不可恢复！')) return;
  try { const j = await api('/files/clear', { method:'POST', body:'{}' });
        toast('已清理 ' + j.removed + ' 个文件'); refreshFiles(); } catch (e) { toast('失败：' + e.message); }
};

/* ---------- 消息 / 动态 ---------- */
async function refreshMsgs() {
  const j = await api('/messages');
  const box = $('#msgs');
  if (!j.msgs.length) { box.innerHTML = '<div class="empty">暂无消息</div>'; return; }
  box.innerHTML = j.msgs.slice().reverse().map(m => `<div style="padding:7px 4px;border-bottom:1px solid rgba(255,255,255,.07)">
    <span class="mono">${fmtTime(m.ts)}</span>
    <span class="mono" style="color:#7fd0ff"> ${m.ip}</span>
    ${m.sys ? '<span class="pill off" style="margin-left:6px">系统</span>' : ''}
    ${m.to && m.to !== 'all' ? '<span class="pill on" style="margin-left:6px">→ ' + m.to + '</span>' : ''}
    <div style="margin-top:3px">${String(m.text).replace(/[<>&]/g, c => ({'<':'&lt;','>':'&gt;','&':'&amp;'}[c]))}</div>
  </div>`).join('');
}
$('#msgs-clear').onclick = async () => {
  if (!confirm('清空全部消息记录？')) return;
  try { await api('/messages/clear', { method:'POST', body:'{}' }); toast('已清空'); refreshMsgs(); }
  catch (e) { toast('失败：' + e.message); }
};
$('#bc-go').onclick = async () => {
  const t = $('#bc-in').value.trim();
  if (!t) return;
  try { await api('/broadcast', { method:'POST', body: JSON.stringify({ text: t }) });
        toast('已播报'); $('#bc-in').value = ''; refreshMsgs(); } catch (e) { toast('失败：' + e.message); }
};
async function refreshLogs() {
  const j = await api('/logs');
  const box = $('#logs');
  box.textContent = j.logs.length ? j.logs.map(l => '[' + fmtTime(l.ts) + '] ' + l.text).join('\n')
                                  : '暂无动态';
  box.scrollTop = box.scrollHeight;
}
$('#log-clear').onclick = async () => {
  if (!confirm('清空传输动态？')) return;
  try { await api('/logs/clear', { method:'POST', body:'{}' }); toast('已清空'); refreshLogs(); }
  catch (e) { toast('失败：' + e.message); }
};

/* ---------- 接入限流 ---------- */
async function refreshRate() {
  try {
    const j = await api('/rate');
    const L = j.limits;
    $('#lim-fail').value = L.failPerIp;
    $('#lim-lock').value = Math.round(L.failLockSec / 60);
    $('#lim-ip').value = L.authPerIpHour;
    $('#lim-all').value = L.authPerHour;
    $('#lim-dev').value = L.maxDevices;
    const locked = Object.keys(j.lockedIps || {});
    $('#rate-state').textContent = locked.length
      ? '已锁 ' + locked.length + ' 个来源'
      : '正常';
    $('#stat-rate').innerHTML = [
      ['在线设备', j.online + ' 台'],
      ['全局近1小时接入', j.globalAuthsLastHour + ' 次'],
      ['受限来源', locked.length + ' 个'],
    ].map(([k, v]) => `<div class="item"><div class="k">${k}</div><div class="v">${v}</div></div>`).join('');
    $('#rate-locked').textContent = locked.length
      ? '当前被锁定：\n' + locked.map(ip => `  ${ip}  剩余 ${Math.ceil(j.lockedIps[ip] / 60)} 分钟`).join('\n')
      : '当前无被锁定的来源';
  } catch (e) { /* 静默 */ }
}
$('#lim-save').onclick = async () => {
  try {
    const j = await api('/rate/limits', { method:'POST', body: JSON.stringify({ limits: {
      failPerIp: +$('#lim-fail').value || 0,
      failLockSec: (+$('#lim-lock').value || 1) * 60,
      authPerIpHour: +$('#lim-ip').value || 0,
      authPerHour: +$('#lim-all').value || 0,
      maxDevices: +$('#lim-dev').value || 0,
    }})});
    toast('已保存并生效'); refreshRate();
  } catch (e) { toast('失败：' + e.message); }
};
$('#rate-reset').onclick = async () => {
  if (!confirm('解除全部限流锁定并清空计数记录？')) return;
  try { await api('/rate/reset', { method:'POST', body:'{}' });
        toast('已解除全部锁定'); refreshRate(); } catch (e) { toast('失败：' + e.message); }
};

/* ---------- 设备 ---------- */
async function refreshDevices() {
  const j = await api('/devices');
  const tb = $('#dev-tb').querySelector('tbody');
  if (!j.devices.length) { tb.innerHTML = '<tr><td class="empty">暂无设备</td></tr>'; return; }
  tb.innerHTML = j.devices.map(d => `<tr>
    <td class="mono">${esc(d.ip)}</td><td>${esc(d.plat)}${d.name ? ' · ' + esc(d.name) : ''}</td>
    <td style="white-space:nowrap">${fmtTime(d.last)}</td>
    <td style="text-align:right"><button class="btn danger" data-ban="${d.ip}">封禁</button></td>
  </tr>`).join('');
  tb.querySelectorAll('[data-ban]').forEach(b => b.onclick = async () => {
    if (!confirm('封禁 ' + b.dataset.ban + ' 的访问？')) return;
    try { await api('/ban', { method:'POST', body: JSON.stringify({ ip: b.dataset.ban }) });
          toast('已封禁'); refreshDevices(); } catch (e) { toast('失败：' + e.message); }
  });
}
$('#dev-kick').onclick = async () => {
  if (!confirm('踢出全部设备会话？它们需要重新输入连接码。')) return;
  try { const j = await api('/kick', { method:'POST', body:'{}' });
        toast('已踢出 ' + j.kicked + ' 个会话'); refreshAll(); } catch (e) { toast('失败：' + e.message); }
};

/* ---------- 设置 / 穿透 / 密码 ---------- */
$('#clean-set').onclick = async () => {
  try { await api('/settings', { method:'POST', body: JSON.stringify({ autocleanDays: +$('#clean-sel').value }) });
        toast('已应用'); } catch (e) { toast('失败：' + e.message); }
};
$('#host-add').onclick = async () => {
  const v = $('#host-in').value.trim();
  if (!v) return;
  try { const j = await api('/settings', { method:'POST', body: JSON.stringify({ allowedHost: v }) });
        toast('已添加'); $('#host-in').value = '';
        $('#hosts').textContent = '信任域名：' + (j.hosts.join('、') || '（无）');
  } catch (e) { toast('失败：' + e.message); }
};
$('#frp-start').onclick = async () => {
  $('#frp-start').disabled = true;
  try { const j = await api('/frp/start', { method:'POST', body:'{}' });
        toast(j.msg || '已启动'); refreshAll(); refreshFrpLog(); }
  catch (e) { toast('失败：' + e.message); }
  finally { $('#frp-start').disabled = false; }
};
$('#frp-stop').onclick = async () => {
  try { const j = await api('/frp/stop', { method:'POST', body:'{}' });
        toast(j.msg || '已停止'); refreshAll(); refreshFrpLog(); } catch (e) { toast('失败：' + e.message); }
};
async function refreshFrpLog() {
  try { const j = await api('/frp'); $('#frp-log').textContent = j.log || '（无日志）'; } catch (e) {}
}
$('#pw-set').onclick = async () => {
  const o = $('#old-pw').value, n = $('#new-pw').value;
  if (!o || !n) { toast('请填写当前与新密码'); return; }
  try { await api('/password', { method:'POST', body: JSON.stringify({ old: o, new: n }) });
        toast('密码已修改，请重新登录'); $('#old-pw').value = ''; $('#new-pw').value = '';
        setTimeout(showLogin, 900);
  } catch (e) { toast('失败：' + e.message); }
};
$('#btn-refresh').onclick = () => { refreshAll(); refreshPins(); refreshFiles(); refreshMsgs(); refreshLogs(); refreshDevices(); refreshRate(); refreshFrpLog(); };

/* ---------- 启动 ---------- */
(async () => {
  try {
    const r = await fetch('/api/admin/ping');
    if (r.ok) { showMain(); }
    else { showLogin(); }
  } catch (e) { showLogin(); }
  // 未登录时也拉一次 hosts 展示
  try { const s = await api('/overview'); $('#hosts').textContent = '信任域名：' + ((s.hosts||[]).join('、') || '（无）'); } catch (e) {}
})();
/* 2026-10-09 修复：此前这一串是裸调 7 个 async 函数，任何一个失败（最典型的是管理会话
   2 小时过期后 api() 抛 401）都会变成 unhandled rejection —— 界面从此静默冻结在旧数据上，
   用户看不到任何提示。改成 allSettled 统一收口，并在鉴权失效时回到登录界面。 */
setInterval(() => {
  if ($('#main').classList.contains('hidden')) return;
  Promise.allSettled([refreshAll(), refreshFiles(), refreshMsgs(), refreshLogs(),
                      refreshDevices(), refreshRate(), refreshPins()]).then(rs => {
    const bad = rs.filter(r => r.status === 'rejected');
    if (!bad.length) return;
    const msg = String((bad[0].reason && bad[0].reason.message) || bad[0].reason || '');
    if (msg.indexOf('401') >= 0 || msg.indexOf('403') >= 0) showLogin();
  });
}, 5000);
</script>
</body>
</html>'''

# 把 6 套皮肤变量块注入两套页面（共用同一份 SKIN_CSS，只维护一处）
UI_HTML = UI_HTML.replace("/*__SKIN__*/", SKIN_CSS)
ADMIN_HTML = ADMIN_HTML.replace("/*__SKIN__*/", SKIN_CSS)


# ================= 启动 =================
def run_gui(httpd):
    """桌面 GUI（tkinter 零依赖）：视觉对齐 Web 端 —— 渐变背景/圆角卡片/聊天气泡/扫描线动画"""
    try:
        import tkinter as tk
    except ImportError:
        print("  ⚠ 未安装 tkinter，回退到命令行模式")
        first_ip = (lan_ips() or ["127.0.0.1"])[0]
        webbrowser.open(f"http://{first_ip}:{PORT}")
        httpd.serve_forever()
        return

    BG1, BG2 = "#0f2b46", "#0a1828"
    HEAD_TOP, HEAD_BOT = (15, 43, 70), (26, 74, 112)
    CARD = "#14304d"
    FG, DIM, ACCENT = "#eaf4ff", "#8fb4d4", "#7fd0ff"

    def cur_urls():
        """局域网免密钥地址（同一 WiFi 内直接可用）"""
        return [f"http://{ip}:{PORT}/" for ip in lan_ips()]

    def cur_primary():
        us = cur_urls()
        if not us:
            return f"http://127.0.0.1:{PORT}"
        return next((u for u in us if "127.0.0.1" not in u), us[0])

    def cur_keyed():
        """带密钥的备用地址（分享给外网 / 穿透场景使用）"""
        return next((f"http://{ip}:{PORT}/?key={ACCESS_KEY}"
                     for ip in lan_ips() if not ip.startswith("127.")), "")

    primary = cur_primary()

    root = tk.Tk()
    root.title("飞传 · 局域网文件互传  :%d" % PORT)
    root.configure(bg=BG1)
    W = 620
    # 自适应屏幕：窗口不超出可用高度
    root.update_idletasks()
    scr_w, scr_h = root.winfo_screenwidth(), root.winfo_screenheight()
    win_h = min(900, scr_h - 80)
    win_w = min(W, scr_w - 40)
    pos_x = max(10, scr_w - win_w - 24)
    root.geometry(f"{win_w}x{win_h}+{pos_x}+30")
    root.minsize(W, 560)          # 不允许拖得比内容窄（否则右侧会被裁掉）
    root.resizable(False, True)   # 只允许上下调整高度
    root.attributes("-topmost", True)   # 置顶，避免被其他窗口挡住

    CW = W - 24   # 内容区宽度

    def lerp(c1, c2, t):
        return "#%02x%02x%02x" % tuple(int(a + (b - a) * t) for a, b in zip(c1, c2))

    def round_rect(cv, x1, y1, x2, y2, r=16, **kw):
        pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
               x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
        return cv.create_polygon(pts, smooth=True, **kw)

    # ---------- 卡片工厂（所有卡片共用同一套外观） ----------
    FONT = "Microsoft YaHei"
    CARD_FILL, CARD_LINE, ENTRY_BG = "#16375a", "#2a5a8a", "#0a1a2c"
    ENTRY_KW = dict(bg=ENTRY_BG, fg=FG, bd=0, insertbackground=FG)

    def make_card(height, pady=(10, 0), parent=None, width=None, before=None):
        """统一的圆角卡片容器（圆角 + 描边；parent 指定所属标签页，before 指定 pack 次序）"""
        w = width or CW
        cv = tk.Canvas(parent if parent is not None else root, width=w, height=height,
                       bg=CARD, highlightthickness=0)
        if before is not None:
            cv.pack(fill="x", padx=0, pady=pady, before=before)
        else:
            cv.pack(fill="x", padx=0, pady=pady)
        round_rect(cv, 2, 2, w - 2, height - 2, r=18, fill=CARD_FILL, outline=CARD_LINE)
        return cv

    def card_title(cv, text, y=28):
        """卡片标题（左上角，12pt 加粗）"""
        return cv.create_text(24, y, text=text, font=(FONT, 12, "bold"), fill=FG, anchor="w")

    # ---------- 标签页：把「消息 / 设备 / 穿透 / 动态」分区 ----------
    # 2026-10-09 重排：原来是一条长滚动页（二维码+消息+设备+穿透+日志堆在一起，
    # 要滚很久才能找到东西），现在按功能区切成 4 个标签页，一屏只看一件事。
    tabbar = tk.Canvas(root, width=W, height=46, bg=BG1, highlightthickness=0)
    tabbar.pack(fill="x", pady=(8, 0))
    page_wrap = tk.Frame(root, bg=BG1)
    page_wrap.pack(fill="both", expand=True, padx=12)
    TABS = [("msg", "💬  消息"), ("dev", "🔗  设备"), ("frp", "🌐  穿透"), ("log", "📜  动态")]
    pages = {k: tk.Frame(page_wrap, bg=BG1) for k, _ in TABS}
    tab_items = {}
    for _i, (_k, _label) in enumerate(TABS):
        _x = 24 + _i * 102
        _r = round_rect(tabbar, _x, 8, _x + 94, 40, r=12, fill=CARD, outline="", width=0)
        _t = tabbar.create_text(_x + 47, 24, text=_label, font=(FONT, 10, "bold"), fill=DIM)
        tab_items[_k] = (_r, _t)

    def show_tab(key):
        """切换标签页：选中项高亮 + 主题色描边光晕"""
        for k, f in pages.items():
            f.pack_forget()
        pages[key].pack(fill="both", expand=True)
        for k, (r, t) in tab_items.items():
            on = (k == key)
            tabbar.itemconfig(r, fill=("#1d4a74" if on else CARD),
                              outline=(ACCENT if on else ""), width=(2 if on else 0))
            tabbar.itemconfig(t, fill=(FG if on else DIM))

    for _k, _ in TABS:
        _r, _t = tab_items[_k]
        for _item in (_r, _t):
            tabbar.tag_bind(_item, "<Button-1>", lambda e, k=_k: show_tab(k))
        tabbar.tag_bind(_r, "<Enter>", lambda e: tabbar.config(cursor="hand2"))
        tabbar.tag_bind(_r, "<Leave>", lambda e: tabbar.config(cursor=""))

    # ---------- 头部：紧凑一条（渐变 + 标题 + 状态；按钮在下方 draw_btn 处补画） ----------
    head = tk.Canvas(root, width=W, height=68, bg=BG2, highlightthickness=0)
    head.pack(fill="x", before=tabbar)   # 显式指定次序：head 的代码在 tabbar 之后，否则会被排到窗口底部
    for i in range(68):
        head.create_line(0, i, W, i, fill=lerp(HEAD_TOP, HEAD_BOT, i / 68))
    head.create_text(30, 34, text="⚡", font=("Segoe UI Emoji", 21), fill="#ffd93d")
    title_txt = head.create_text(62, 26, text="飞 传", font=(FONT, 18, "bold"), fill=ACCENT, anchor="w")
    head.create_text(62, 48, text="局域网文件互传 · 免安装 · 不联网", font=(FONT, 9), fill=DIM, anchor="w")
    status_txt = head.create_text(302, 25, text="🟢 服务运行中 · 端口 %d" % PORT,
                                  font=(FONT, 10, "bold"), fill="#7ed957", anchor="w")
    head.create_text(302, 47, text="本机 " + PC_NAME, font=(FONT, 9), fill=DIM, anchor="w")

    def pulse():
        colors = [ACCENT, "#a5d8ff", "#ffffff", "#a5d8ff"]
        head.itemconfig(title_txt, fill=colors[int(time.time() * 2) % 4])
        root.after(500, pulse)
    pulse()

    # ---------- 连接卡：手机扫码 + 地址 + 连接码（顶部常驻，切标签页也不消失） ----------
    # 2026-10-09 二次调整：之前右侧的说明文字与「提醒」勾选框压到了二维码上。
    # 现在严格分左右两栏 —— 左栏所有文字/控件限制在 x ≤ 396，右栏 x 400~576 只放二维码。
    qr_cv = make_card(248, pady=(8, 0), parent=root, before=tabbar)
    card_title(qr_cv, "📱 手机扫码直连", y=28)
    qr_cv.create_text(168, 28, text="同一 WiFi 内免密钥", font=(FONT, 9), fill=DIM, anchor="w")
    url_txt = qr_cv.create_text(24, 58, text=primary, font=("Consolas", 14, "bold"), fill=ACCENT, anchor="w")
    qr_cv.create_text(24, 82, text="↑ 点地址即复制", font=(FONT, 8), fill=DIM, anchor="w")
    key_txt = qr_cv.create_text(24, 104, text="", font=("Consolas", 8), fill="#6f9cc0", anchor="w")
    qr_cv.create_text(24, 124, text="（带 key 的地址用于分享给公网 / 外地的人）", font=(FONT, 8), fill=DIM, anchor="w")
    pin_line = qr_cv.create_text(24, 154, text="", font=(FONT, 10, "bold"), fill="#ffd93d",
                                 anchor="w", width=370)
    # 临时上传码状态（限时让别人往共享文件夹传文件；只上传，不影响你自己的权限）
    ticket_ui = {"on": False, "deadline": 0, "uploads": 0, "url": ""}
    qr_box = tk.Canvas(qr_cv, width=176, height=176, bg="white", highlightthickness=0)
    qr_cv.create_window(CW - 106, 112, window=qr_box)

    def draw_qr(text, target=None, side=176):
        """重绘二维码（控件必须与二维码背景同色，否则透底色导致扫描失败）。

        target / side：可画到任意白底 Canvas（穿透页的公网码也复用它），默认画主连接卡那张。"""
        cv = target or qr_box
        cv.configure(bg="white")
        cv.delete("all")
        try:
            m = qr_matrix(text)
        except Exception:
            m = None
        if m:
            n = len(m)
            scale = (side - 20) // n
            off = (side - n * scale) // 2
            for yy in range(n):
                for xx in range(n):
                    if m[yy][xx]:
                        cv.create_rectangle(off + xx * scale, off + yy * scale,
                                            off + (xx + 1) * scale, off + (yy + 1) * scale,
                                            fill="#000", width=0)
        else:
            cv.create_text(side // 2, side // 2, text="二维码生成失败", fill="#555", font=(FONT, 10))
    draw_qr(primary)
    scan_line = qr_cv.create_line(CW - 190, 24, CW - 22, 24, fill="#4dd0e1", width=2)
    def scan_anim():
        y = 24 + (time.time() * 60 % 168)
        qr_cv.coords(scan_line, CW - 190, y, CW - 22, y)
        root.after(40, scan_anim)
    scan_anim()

    def copy_url():
        p = cur_primary()   # 局域网免密钥地址
        root.clipboard_clear()
        root.clipboard_append(p)
        qr_cv.itemconfig(url_txt, text="已复制 ✅ " + p)
        root.after(1200, lambda: qr_cv.itemconfig(url_txt, text=cur_primary()))

    def copy_keyed():
        k = cur_keyed()
        if not k:
            return
        root.clipboard_clear()
        root.clipboard_append(k)
        qr_cv.itemconfig(key_txt, text="已复制密钥链接 ✅")
        root.after(1200, lambda: qr_cv.itemconfig(key_txt, text=cur_keyed()))

    qr_cv.tag_bind(url_txt, "<Button-1>", lambda e: copy_url())
    qr_cv.tag_bind(url_txt, "<Enter>", lambda e: qr_cv.config(cursor="hand2"))
    qr_cv.tag_bind(url_txt, "<Leave>", lambda e: qr_cv.config(cursor=""))
    qr_cv.tag_bind(key_txt, "<Button-1>", lambda e: copy_keyed())
    qr_cv.tag_bind(key_txt, "<Enter>", lambda e: qr_cv.config(cursor="hand2"))
    qr_cv.tag_bind(key_txt, "<Leave>", lambda e: qr_cv.config(cursor=""))

    # ---------- ① 消息标签页 ----------
    msg_cv = make_card(430, pady=(10, 0), parent=pages["msg"])
    card_title(msg_cv, "💬 设备消息", y=28)
    msg_cv.create_text(CW - 24, 28, text="点气泡即复制 · 保留 200 条", font=(FONT, 9), fill=DIM, anchor="e")

    chat = tk.Text(msg_cv, width=78, height=14, bg="#0a1a2c", fg=FG, bd=0,
                   font=(FONT, 10), padx=10, pady=8, wrap="word", state="disabled")
    msg_cv.create_window(24, 46, window=chat, anchor="nw", width=CW - 48, height=286)
    chat.tag_config("self", justify="right", background="#2f7fd1", foreground="#ffffff",
                    lmargin1=90, lmargin2=90, rmargin=10, spacing1=4, spacing3=4)
    chat.tag_config("other", justify="left", background="#22456b", foreground=FG,
                    lmargin1=10, lmargin2=10, rmargin=90, spacing1=4, spacing3=4)
    chat.tag_config("sys", justify="center", background="#122c47", foreground="#9cc9ea",
                    font=("Microsoft YaHei", 9), spacing1=3, spacing3=3)
    chat.tag_config("meta", foreground="#9cc3e4", font=("Microsoft YaHei", 8))

    def on_chat_click(event):
        idx = chat.index(f"@{event.x},{event.y}")
        tag_names = chat.tag_names(idx)
        for t in tag_names:
            if t.startswith("msg-"):
                text = chat.get(t + ".first", t + ".last")
                root.clipboard_clear()
                root.clipboard_append(text)
                toast_var.set("📋 已复制到剪贴板")
                root.after(1500, lambda: toast_var.set(""))
                return
    chat.bind("<Button-1>", on_chat_click)

    chat_in = tk.Entry(msg_cv, font=(FONT, 11), bg="#0a1a2c", fg=FG,
                       bd=0, insertbackground=FG)
    msg_cv.create_window(24, 348, window=chat_in, anchor="nw", width=CW - 150, height=32)
    toast_var = tk.StringVar(value="")

    def send_from_gui(text):
        """发一条消息，返回 True 表示确实发出去了。

        2026-10-09 修复：此前不看结果，调用方一律清空输入框 ——
        断网/401 重登失败时用户刚打的字直接丢掉，还以为已经发出去了。"""
        text = text.strip()
        if not text:
            return False
        try:
            gui_post_json("/api/messages", {"text": text})
            return True
        except urllib.error.HTTPError as e:
            # urllib 对 401 抛 HTTPError（不会返回带 .status 的响应），
            # 所以这里必须按异常处理，旧写法 getattr(resp,"status")==401 永不成立
            if e.code != 401:
                toast_var.set("发送失败：HTTP " + str(e.code))
                return False
            try:
                gui_login()
                gui_post_json("/api/messages", {"text": text})
                return True
            except OSError as e2:
                toast_var.set("发送失败：" + str(e2)[:40])
                return False
        except OSError as e:
            toast_var.set("发送失败：" + str(e)[:40])
            return False

    def gui_send():
        if send_from_gui(chat_in.get()):
            chat_in.delete(0, "end")
    send_btn = tk.Canvas(msg_cv, width=68, height=32, bg=CARD, highlightthickness=0)
    msg_cv.create_window(CW - 90, 348, window=send_btn, anchor="nw")
    round_rect(send_btn, 2, 2, 66, 30, r=15, fill="#2f7fd1")
    send_btn.create_text(34, 16, text="发送", font=(FONT, 10, "bold"), fill="#fff")
    send_btn.bind("<Button-1>", lambda e: gui_send())
    clip_btn = tk.Canvas(msg_cv, width=44, height=32, bg=CARD, highlightthickness=0)
    msg_cv.create_window(CW - 148, 348, window=clip_btn, anchor="nw")
    round_rect(clip_btn, 2, 2, 42, 30, r=15, fill="#22456b")
    clip_btn.create_text(22, 16, text="📋", font=("Segoe UI Emoji", 11), fill="#fff")
    def clip_send(e):
        try:
            text = root.clipboard_get()
            if text.strip():
                send_from_gui(text)
                toast_var.set("📋 剪贴板已发送")
        except tk.TclError:
            toast_var.set("剪贴板是空的")
    clip_btn.bind("<Button-1>", clip_send)
    toast_txt = msg_cv.create_text(24, 398, text="", font=(FONT, 9), fill="#7ed957", anchor="w")
    toast_var.trace_add("write", lambda *a: msg_cv.itemconfig(toast_txt, text=toast_var.get()))

    def chat_enter(e):
        gui_send()
        return "break"
    chat_in.bind("<Return>", chat_enter)

    # ---------- ② 设备标签页 ----------
    dev_cv = make_card(330, pady=(10, 0), parent=pages["dev"])
    card_title(dev_cv, "🔗 在线设备", y=28)
    dev_txt = dev_cv.create_text(24, 64, text="检测中…", font=(FONT, 11), fill=FG, anchor="nw")
    dev_cv.create_text(24, 112, text="💾 共享目录（手机传过来的文件都落在这里）", font=(FONT, 9), fill=DIM, anchor="w")
    dev_cv.create_text(24, 132, text=SHARE, font=("Consolas", 9), fill=ACCENT, anchor="w")
    dev_cv.create_text(24, 180, text="🌐 信任的穿透域名（白名单）", font=(FONT, 10, "bold"), fill=FG, anchor="w")
    dev_cv.create_text(24, 202, text="只有登记在这里的域名，从公网访问才不会被 403 拒绝。\n"
                                     "填 frp 面板 / FRP Manager 分配给这台电脑的域名或 IP（不带 http:// 和端口）。",
                       font=(FONT, 8), fill=DIM, anchor="nw", justify="left")
    host_in = tk.Entry(dev_cv, font=(FONT, 9), bg="#0a1a2c", fg=FG,
                       bd=0, insertbackground=FG, width=34)
    dev_cv.create_window(24, 244, window=host_in, anchor="nw", width=CW - 190, height=28)
    dev_cv.create_text(CW - 24, 258, text="← 回车添加", font=(FONT, 9), fill=DIM, anchor="e")

    # ---------- ③ 穿透标签页（frp） ----------
    # 2026-10-09 重做（用户反馈"这一栏是空的，我不知道怎么填"）：自动回填 + 逐字段说明。
    # 2026-10-17 再加：右侧 **公网地址二维码**（外地的人扫码直接访问，用户需求）。
    frp_cv = make_card(500, pady=(10, 0), parent=pages["frp"])
    card_title(frp_cv, "🌐 内网穿透（frp）", y=28)
    frp_state_txt = frp_cv.create_text(CW - 24, 28, text="未安装", font=(FONT, 10, "bold"),
                                       fill=DIM, anchor="e")

    _fc = frp_read_conf()
    _srv, _rport = _fc.get("server", ""), _fc.get("remotePort", "")

    def _pub_url(with_key=True):
        """公网访问地址（穿透服务器 + 远程端口）。with_key=True 时带上万能访问密钥。"""
        if not (_srv and _rport):
            return ""
        u = "http://%s:%s/" % (_srv, _rport)
        return (u + "?key=" + ACCESS_KEY) if with_key else u

    frp_cv.create_text(24, 56, text="公网地址", font=(FONT, 10, "bold"), fill=ACCENT, anchor="w")
    _pub_plain = _pub_url(False)
    pub_txt = frp_cv.create_text(24, 82, text=(_pub_plain or "还没配置穿透"),
                                 font=("Consolas", 13, "bold"), fill=ACCENT, anchor="w")
    frp_cv.create_text(24, 106, text="↑ 点地址复制（对方打开后需输连接码）", font=(FONT, 8),
                       fill=DIM, anchor="w")
    pub_key_txt = frp_cv.create_text(24, 128, text="", font=("Consolas", 8), fill="#6f9cc0",
                                     anchor="w", width=366)
    frp_cv.create_text(24, 150, text="下面这条带 key 的地址：扫右侧二维码可直接进入（含访问密钥，慎分享）",
                       font=(FONT, 8), fill=DIM, anchor="w", width=366)

    # 公网二维码（右侧，不与左栏文字重叠：左栏硬边界 x ≤ 396）
    pub_qr = tk.Canvas(frp_cv, width=168, height=168, bg="white", highlightthickness=0)
    frp_cv.create_window(CW - 106, 108, window=pub_qr)
    frp_cv.create_text(CW - 106, 202, text="扫码访问公网地址", font=(FONT, 8), fill=DIM)

    def _paint_pub_qr():
        u = _pub_url(True)
        if u:
            draw_qr(u, target=pub_qr, side=168)
            frp_cv.itemconfig(pub_key_txt, text=u)
        else:
            pub_qr.configure(bg=CARD_FILL)
            pub_qr.delete("all")
            pub_qr.create_text(84, 84, text="未配置穿透", fill=DIM, font=(FONT, 9))
            frp_cv.itemconfig(pub_key_txt, text="")
    _paint_pub_qr()

    frp_cv.create_text(24, 180, text="参数（已自动载入 frpc.toml 里的值，可直接改）", font=(FONT, 10, "bold"),
                       fill=ACCENT, anchor="w")

    def frp_field(x, y, w, label, default="", hint=""):
        """一个「标签 + 输入框 + 灰字说明」的组合"""
        frp_cv.create_text(x, y, text=label, font=(FONT, 9, "bold"), fill=FG, anchor="w")
        e = tk.Entry(frp_cv, font=("Consolas", 9), bg="#0a1a2c", fg=FG, bd=0,
                     insertbackground=FG, width=max(6, int(w / 9)))
        if default:
            e.insert(0, str(default))
        frp_cv.create_window(x, y + 16, window=e, anchor="nw", width=w, height=24)
        if hint:
            frp_cv.create_text(x, y + 44, text=hint, font=(FONT, 8), fill=DIM, anchor="w")
        return e

    frp_server = frp_field(24, 204, 200, "服务器地址", _fc.get("server", ""), "面板给的域名/IP")
    frp_port = frp_field(240, 204, 130, "服务端口", _fc.get("port", "") or "7000", "本机 1210")
    frp_user = frp_field(24, 282, 200, "用户标识", _fc.get("user", ""), "面板型填")
    frp_token = frp_field(240, 282, 130, "Token", _fc.get("token", ""), "标准 frps 用")
    frp_pname = frp_field(24, 360, 200, "隧道名", _fc.get("proxyName", ""), "面板里的隧道名")
    frp_rport = frp_field(240, 360, 130, "远程端口", _fc.get("remotePort", "") or "18765", "公网端口")

    # 公网地址：点一下复制；改了服务器/远程端口后二维码与地址实时跟着变
    def copy_pub(e=None):
        u = _pub_url(False)
        if not u:
            toast_var.set("还没配置穿透地址")
            root.after(2000, lambda: toast_var.set(""))
            return
        root.clipboard_clear()
        root.clipboard_append(u)
        toast_var.set("📋 公网地址已复制：" + u)
        root.after(2500, lambda: toast_var.set(""))
    frp_cv.tag_bind(pub_txt, "<Button-1>", copy_pub)
    frp_cv.tag_bind(pub_txt, "<Enter>", lambda e: frp_cv.config(cursor="hand2"))
    frp_cv.tag_bind(pub_txt, "<Leave>", lambda e: frp_cv.config(cursor=""))

    def _refresh_pub_addr(event=None):
        nonlocal _srv, _rport
        _srv = frp_server.get().strip() or _srv
        _rport = frp_rport.get().strip() or _rport
        frp_cv.itemconfig(pub_txt, text=(_pub_url(False) or "还没配置穿透"))
        _paint_pub_qr()
    frp_server.bind("<KeyRelease>", _refresh_pub_addr)
    frp_rport.bind("<KeyRelease>", _refresh_pub_addr)

    def frp_status_refresh():
        st = frp_state()
        installed = frp_installed()
        txt = ("🟢 运行中 → %s:%s" % (st["remoteHost"], st["remotePort"])) if st["running"] \
            else ("已就绪" if installed else "未安装")
        frp_cv.itemconfig(frp_state_txt, text=txt, fill=("#7ed957" if st["running"] else DIM))

    def gui_frp_start(e=None):
        sv = frp_server.get().strip()
        if not sv:
            toast_var.set("请先填穿透服务器地址（如 frp.example.com）")
            return
        # 2026-10-09 修复：这里此前**不校验就写进信任域名白名单并落盘**（服务端那条路径有
        # host_valid，GUI 这条漏了）—— 填错会永久留在 settings.json，重启后仍参与 Host 判断
        if not host_valid(sv):
            toast_var.set("服务器地址不合法（只允许字母、数字、点、横线）")
            return
        if not frp_installed():
            toast_var.set("正在下载 frp 组件…")
            root.update_idletasks()      # update() 会在按钮回调里重入事件循环
            ok, msg = frp_download()
            if not ok:
                toast_var.set(msg)
                return
        try:
            rp = int(frp_rport.get() or 18765)
            pt = int(frp_port.get() or 7000)
        except ValueError:
            toast_var.set("端口必须是数字")
            return
        if not (1 <= rp <= 65535) or not (1 <= pt <= 65535):
            toast_var.set("端口需在 1-65535 之间")
            return
        ok, msg = frp_start(sv, pt, frp_token.get().strip(), rp,
                            user=frp_user.get().strip(),
                            proxy_name=frp_pname.get().strip())
        if ok:
            # 只有确实启动成功，才把域名写进信任白名单并落盘
            with LOCK:
                EXTRA_HOSTS.add(sv.lower())
            save_settings()
        toast_var.set(msg)
        frp_status_refresh()

    def gui_frp_stop(e=None):
        ok, msg = frp_stop()
        toast_var.set(msg)
        frp_status_refresh()

    frp_sbtn = tk.Canvas(frp_cv, width=118, height=32, bg=CARD, highlightthickness=0)
    frp_cv.create_window(24, 436, window=frp_sbtn, anchor="nw")
    round_rect(frp_sbtn, 2, 2, 116, 30, r=15, fill="#2a7a4a")
    frp_sbtn.create_text(59, 16, text="▶ 启动穿透", font=(FONT, 10, "bold"), fill="#fff")
    frp_sbtn.bind("<Button-1>", gui_frp_start)
    frp_tbtn = tk.Canvas(frp_cv, width=100, height=32, bg=CARD, highlightthickness=0)
    frp_cv.create_window(154, 436, window=frp_tbtn, anchor="nw")
    round_rect(frp_tbtn, 2, 2, 98, 30, r=15, fill="#8a2a3a")
    frp_tbtn.create_text(50, 16, text="⏹ 停止", font=(FONT, 10, "bold"), fill="#fff")
    frp_tbtn.bind("<Button-1>", gui_frp_stop)
    frp_cv.create_text(268, 452, text="首次启动会自动下载 frpc.exe（约 14 MB）", font=(FONT, 8),
                       fill=DIM, anchor="w")

    # ---------- ④ 动态标签页 ----------
    log_cv = make_card(430, pady=(10, 0), parent=pages["log"])
    card_title(log_cv, "📜 传输动态", y=28)
    log_cv.create_text(CW - 24, 28, text="保留最近 200 条", font=(FONT, 9), fill=DIM, anchor="e")
    log_text = tk.Text(log_cv, width=86, height=18, bg="#0a1a2c", fg="#cfe7fb", bd=0,
                       font=("Consolas", 9), state="disabled", padx=8, pady=6)
    log_cv.create_window(24, 46, window=log_text, anchor="nw", width=CW - 48, height=366)

    # ---------- 连接卡里的开关（原底部条已撤，功能挪到连接卡/头部） ----------
    pin_var = tk.BooleanVar(value=bool(PINS))
    alerts_var = tk.BooleanVar(value=True)

    def _fmt_left(sec):
        if sec is None:
            return "永不过期"
        if sec >= 3600:
            return f"剩 {sec // 3600}h{sec % 3600 // 60:02d}m"
        if sec >= 60:
            return f"剩 {sec // 60}m{sec % 60:02d}s"
        return f"剩 {sec}s"

    def refresh_pin():
        snap = pin_snapshot()
        codes = snap["codes"]
        if codes:
            parts = []
            for c in codes:
                if c in RANDOM_PINS:
                    parts.append(f"{c}[随机·{_fmt_left(pin_remaining(c))}]")
                else:
                    parts.append(f"{c}[自定义·永久]")
            txt = "🔒 连接码：" + "  ".join(parts)
        else:
            txt = "🔓 局域网免密钥（同 WiFi 直接访问）"
        qr_cv.itemconfig(pin_line, text=txt)
        # 局域网地址恒免密钥；换连接码会轮换密钥，需同步刷新备用（带密钥）地址
        p = cur_primary()
        qr_cv.itemconfig(url_txt, text=p)
        qr_cv.itemconfig(key_txt, text=cur_keyed())
        # 临时上传码生效时二维码显示的是那张临时码，别在这里被覆盖回去
        draw_qr(ticket_ui["url"] if ticket_ui["on"] else p)

    def toggle_pin():
        global ACCESS_KEY
        with LOCK:
            sessions.clear()
        # 轮换访问密钥：key_ok() 不受 sessions 影响，只清会话无法吊销已泄露的
        # ?key= 链接；换连接码时必须一并作废旧密钥，否则旧链接仍然畅通
        ACCESS_KEY = secrets.token_hex(6)
        if pin_var.get():
            with LOCK:
                # 开启时若一个码都没有，给一个随机码；已有自定义码则保留
                if not PINS:
                    code = f"{secrets.randbelow(9000) + 1000}"
                    PINS.append(code)
                    RANDOM_PINS[code] = time.time()
            log_event(f"🔒 已启用连接码（随机码 {ttl_text()} 有效），访问密钥已更新")
        else:
            with LOCK:
                PINS.clear()
                RANDOM_PINS.clear()
            log_event("🔓 已关闭连接码（免密模式），访问密钥已更新")
        gui_login()   # 重新建立本机会话（开启时登录 / 关闭时无需）
        refresh_pin()

    def roll_random_pin():
        """只更换随机码，保留自定义码不动；新随机码重新计时"""
        global ACCESS_KEY
        with LOCK:
            old = [c for c in PINS if c in RANDOM_PINS]
            for c in old:
                PINS.remove(c)
            RANDOM_PINS.clear()
            code = f"{secrets.randbelow(9000) + 1000}"
            while code in PINS:
                code = f"{secrets.randbelow(9000) + 1000}"
            PINS.append(code)
            RANDOM_PINS[code] = time.time()
            sessions.clear()
        ACCESS_KEY = secrets.token_hex(6)
        if not pin_var.get():
            pin_var.set(True)
        log_event(f"🔄 随机连接码已更换（{ttl_text()}有效）")
        gui_login()
        refresh_pin()

    _pin_chk = tk.Checkbutton(qr_cv, text="启用连接码", variable=pin_var, command=toggle_pin,
                              bg=CARD_FILL, fg=FG, activebackground=CARD_FILL, activeforeground=FG,
                              selectcolor=ENTRY_BG, font=(FONT, 9), highlightthickness=0, bd=0)
    qr_cv.create_window(24, 182, window=_pin_chk, anchor="w")
    # 文案收短，避免右侧压到二维码（左栏硬边界 x=396）
    _alert_chk = tk.Checkbutton(qr_cv, text="🔔 新消息提醒", variable=alerts_var,
                                bg=CARD_FILL, fg=FG, activebackground=CARD_FILL,
                                activeforeground=FG, selectcolor=ENTRY_BG, font=(FONT, 9),
                                highlightthickness=0, bd=0)
    qr_cv.create_window(252, 182, window=_alert_chk, anchor="w")
    refresh_pin()

    def open_folder():
        try:
            os.startfile(SHARE)
        except AttributeError:
            webbrowser.open("file://" + SHARE)

    def draw_btn(cv, x, y, w, h, text, fill, cmd):
        r = round_rect(cv, x, y, x + w, y + h, r=14, fill=fill, width=0)
        tid = cv.create_text(x + w / 2, y + h / 2, text=text, font=("Microsoft YaHei", 10, "bold"), fill="#fff")
        def on_click(e):
            cmd()
        def on_enter(e):
            cv.itemconfig(r, outline=ACCENT, width=2)
        def on_leave(e):
            cv.itemconfig(r, outline="", width=0)
        cv.tag_bind(r, "<Button-1>", on_click)
        cv.tag_bind(tid, "<Button-1>", on_click)
        cv.tag_bind(r, "<Enter>", on_enter)
        cv.tag_bind(tid, "<Enter>", on_enter)
        cv.tag_bind(r, "<Leave>", on_leave)
        cv.tag_bind(tid, "<Leave>", on_leave)
    # 头部右侧两个按钮 + 连接卡里的换码按钮（原来的底部条已撤掉）
    draw_btn(head, W - 190, 17, 96, 34, "📂 共享目录", "#2a5a8a", open_folder)
    draw_btn(head, W - 86, 17, 72, 34, "❌ 退出", "#8a2a3a", root.destroy)
    draw_btn(qr_cv, 140, 176, 100, 30, "🔄 换随机码", "#4a3a7a", roll_random_pin)

    # ---------- 临时上传码按钮（2026-10-09 新增）----------
    # 用途：请别人往共享文件夹传文件，但不想把连接码/密钥给出去。生成的码限时有效、
    # 只能上传；右侧二维码会切换成这张临时码（扫码即进，页面只留上传卡片）。
    ticket_btn = tk.Canvas(qr_cv, width=196, height=30, bg=CARD, highlightthickness=0)
    qr_cv.create_window(24, 212, window=ticket_btn, anchor="nw")
    _tb_bg = round_rect(ticket_btn, 2, 2, 194, 28, r=14, fill="#2a7a4a")
    _tb_txt = ticket_btn.create_text(97, 15, text="", font=(FONT, 9, "bold"), fill="#fff")

    # 时长选择（10 分钟 ~ 24 小时，另有"自定义…"可填任意分钟数）
    ticket_min = {"v": TICKET_DEFAULT_MIN}
    dur_btn = tk.Canvas(qr_cv, width=160, height=30, bg=CARD, highlightthickness=0)
    qr_cv.create_window(228, 212, window=dur_btn, anchor="nw")
    _db_bg = round_rect(dur_btn, 2, 2, 158, 28, r=14, fill="#22456b")
    _db_txt = dur_btn.create_text(80, 15, text="", font=(FONT, 9), fill="#cfe7fb")

    def _dur_label(m=None):
        m = ticket_min["v"] if m is None else m
        if m < 60:
            return "%d 分钟" % m
        if m % 60 == 0:
            return "%d 小时" % (m // 60)
        return "%d 小时 %d 分" % (m // 60, m % 60)

    def _dur_paint():
        dur_btn.itemconfig(_db_txt, text="⏱ %s ▾" % _dur_label())

    def _set_dur(m):
        ticket_min["v"] = max(1, min(TICKET_MAX_MIN, int(m)))
        _dur_paint()

    def _custom_dur():
        from tkinter import simpledialog
        v = simpledialog.askinteger("自定义时长", "让对方上传的时长（分钟，1 ~ %d）：" % TICKET_MAX_MIN,
                                    parent=root, minvalue=1, maxvalue=TICKET_MAX_MIN,
                                    initialvalue=ticket_min["v"])
        if v:
            _set_dur(v)
            _ticket_paint()

    def _pick_dur(e=None):
        if ticket_ui["on"]:
            toast_var.set("先结束当前上传码，再改时长")
            root.after(2500, lambda: toast_var.set(""))
            return
        menu = tk.Menu(root, tearoff=0)
        for mins, label in TICKET_CHOICES:
            menu.add_command(label=label, command=lambda m=mins: (_set_dur(m), _ticket_paint()))
        menu.add_separator()
        menu.add_command(label="自定义…", command=_custom_dur)
        menu.post(dur_btn.winfo_rootx() + 8, dur_btn.winfo_rooty() + 30)
    dur_btn.bind("<Button-1>", _pick_dur)

    def _ticket_paint():
        """按当前状态刷新按钮文案、时长选择与二维码内容"""
        if ticket_ui["on"]:
            left = max(0, int(ticket_ui["deadline"] - time.time()))
            mm, ss = divmod(left, 60)
            ticket_btn.itemconfig(_tb_bg, fill="#8a2a3a")
            ticket_btn.itemconfig(_tb_txt, text="⏹ 结束（剩 %d:%02d · 收 %d）"
                                  % (mm, ss, ticket_ui["uploads"]))
            dur_btn.itemconfig(_db_bg, fill="#1b3a56")
            draw_qr(ticket_ui["url"])
        else:
            ticket_btn.itemconfig(_tb_bg, fill="#2a7a4a")
            ticket_btn.itemconfig(_tb_txt, text="📤 让对方传文件")
            dur_btn.itemconfig(_db_bg, fill="#22456b")
            _dur_paint()
            draw_qr(cur_primary())

    def ticket_tick():
        """倒计时到点自动结束；顺带刷新"已收几个"（gui_tick 每 700ms 调一次）"""
        if not ticket_ui["on"]:
            return
        if time.time() >= ticket_ui["deadline"]:
            ticket_ui["on"] = False
            _ticket_paint()
            toast_var.set("📤 临时上传码已到期（%d 个文件已收到）" % ticket_ui["uploads"])
            root.after(3000, lambda: toast_var.set(""))
            return
        j = gui_get_json("/api/ticket")
        if j:
            ticket_ui["uploads"] = j.get("uploads", ticket_ui["uploads"])
            if not j.get("on"):
                ticket_ui["on"] = False
                _ticket_paint()
                return
        _ticket_paint()

    def toggle_ticket(e=None):
        if ticket_ui["on"]:
            try:
                gui_post_json("/api/ticket/stop", {})
            except OSError:
                pass
            n = ticket_ui["uploads"]
            ticket_ui.update({"on": False, "deadline": 0, "uploads": 0, "url": ""})
            _ticket_paint()
            toast_var.set("📤 已结束临时上传码（期间收到 %d 个文件）" % n)
            root.after(3000, lambda: toast_var.set(""))
            return
        mins = ticket_min["v"]
        try:
            resp = gui_post_json("/api/ticket", {"minutes": mins})
            data = json.loads(resp.read().decode("utf-8"))
        except (OSError, ValueError) as err:
            toast_var.set("生成临时码失败：" + str(err)[:40])
            return
        ticket_ui.update({"on": True,
                          "deadline": time.time() + data.get("left", mins * 60),
                          "uploads": 0, "url": data.get("url", "")})
        _ticket_paint()
        toast_var.set("📤 已生成（%s）：让对方扫右侧二维码，他只能上传文件" % _dur_label(mins))
        root.after(4000, lambda: toast_var.set(""))
    ticket_btn.bind("<Button-1>", toggle_ticket)

    # 连接码点一下即复制（发给别人时常用）
    def copy_pin(e=None):
        snap2 = pin_snapshot()
        if not snap2["codes"]:
            toast_var.set("当前未启用连接码（局域网内免密钥）")
            return
        txt2 = "  ".join(snap2["codes"])
        root.clipboard_clear()
        root.clipboard_append(txt2)
        toast_var.set("📋 连接码已复制：" + txt2)
        root.after(2000, lambda: toast_var.set(""))
    qr_cv.tag_bind(pin_line, "<Button-1>", copy_pin)
    qr_cv.tag_bind(pin_line, "<Enter>", lambda e: qr_cv.config(cursor="hand2"))
    qr_cv.tag_bind(pin_line, "<Leave>", lambda e: qr_cv.config(cursor=""))

    show_tab("msg")     # 默认停在「消息」页，并让标签高亮
    _ticket_paint()     # 初始化临时上传码按钮文案（二维码此时显示局域网地址）
    root.after(300, chat_in.focus_set)   # 打开就能直接打字

    # ---------- 消息轮询（后台线程 + 队列；有连接码时自动登录携带 Cookie） ----------
    import http.cookiejar
    msg_queue = queue.Queue()
    last_id = [0]
    cookie_jar = http.cookiejar.CookieJar()
    gui_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookie_jar))
    gui_logged_in = [not PINS]

    API_BASE = f"http://127.0.0.1:{PORT}"

    def gui_get_json(path, timeout=3):
        """GUI 侧统一 GET JSON（失败返回 None，不抛异常）"""
        try:
            with gui_opener.open(f"{API_BASE}{path}", timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception:
            return None

    def gui_post_json(path, obj, timeout=3):
        """GUI 侧统一 POST JSON（返回响应对象，异常由调用方处理）"""
        req = urllib.request.Request(
            f"{API_BASE}{path}", data=json.dumps(obj).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        return gui_opener.open(req, timeout=timeout)

    def gui_login():
        """有连接码时用有效码自动登录一次（Cookie 由 opener 保存）"""
        with LOCK:
            codes = list(PINS)
        if not codes:
            gui_logged_in[0] = True
            return True
        for code in codes:
            try:
                gui_post_json("/api/login", {"pin": str(code)})
                gui_logged_in[0] = True
                return True
            except OSError:
                continue      # 这个码不行就试下一个（多码并存时逐个尝试）
        gui_logged_in[0] = False
        return False
    gui_login()

    # ---------- 提醒：蜂鸣 + 任务栏闪烁 ----------
    try:
        import winsound
    except ImportError:
        winsound = None
    def flash_taskbar():
        try:
            import ctypes
            hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
            class FLASHWINFO(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint), ("hwnd", ctypes.c_void_p),
                            ("dwFlags", ctypes.c_uint), ("uCount", ctypes.c_uint),
                            ("dwTimeout", ctypes.c_uint)]
            fi = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 3 | 12, 0, 0)  # FLASHW_ALL|TIMERNOFG
            ctypes.windll.user32.FlashWindowEx(ctypes.byref(fi))
        except Exception:
            pass

    # ---------- 启动时载入历史动态 ----------
    # 注意：tkinter 非线程安全，后台线程只把数据放进队列，
    # 真正的控件操作交给主线程 gui_tick()，避免 RuntimeError/界面错乱
    def load_history():
        data = gui_get_json("/api/history") or {}
        for t in reversed(data.get("transfers", [])):
            EVENTS.put(t.get("text", ""))
    threading.Thread(target=load_history, daemon=True).start()

    def poll_msgs():
        # 注意：这里不能用 gui_get_json（它吞掉异常，会掩盖 401），
        # 必须显式区分 401 以触发重新登录
        while True:
            try:
                req = urllib.request.Request(f"{API_BASE}/api/messages?after={last_id[0]}")
                with gui_opener.open(req, timeout=3) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if data.get("msgs"):
                    msg_queue.put(data["msgs"])
                    last_id[0] = data["msgs"][-1]["id"]
            except urllib.error.HTTPError as e:
                # urllib 对 4xx 抛 HTTPError 而非返回响应，原先的 resp.status==401
                # 分支永不成立，导致 Cookie 失效后消息面板静默停更
                if e.code == 401:
                    gui_login()
                else:
                    time.sleep(1.5)
            except OSError:
                pass
            time.sleep(1.5)
    def add_host(e=None):
        v = host_in.get().strip().lower()
        if not v or "." not in v:
            toast_var.set("域名格式不对（需包含点）")
            return
        host_in.delete(0, "end")
        try:
            gui_post_json("/api/settings", {"allowedHost": v})
            toast_var.set("已信任域名：" + v)
        except OSError as err:
            toast_var.set("添加失败：" + str(err)[:40])
    host_in.bind("<Return>", add_host)
    threading.Thread(target=poll_msgs, daemon=True).start()

    def refresh_msgs():
        shown = []
        while True:
            try:
                shown.extend(msg_queue.get_nowait())
            except queue.Empty:
                break
        if not shown:
            return
        chat.configure(state="normal")
        for m in shown:
            dt = time.strftime("%H:%M", time.localtime(m["ts"]))
            tag = "sys" if m["sys"] else ("self" if m["self"] else "other")
            to_txt = (" → " + m["to"]) if (m.get("to") and m["to"] not in ("all", "127.0.0.1")) else ""
            if tag != "sys":
                who = ("我" + to_txt) if m["self"] else (DEVICE_NAMES.get(m["ip"], "") or m["plat"])
                chat.insert("end", f"{who} · {dt}\n", ("meta", tag))
            chat.insert("end", m["text"] + "\n", (tag, f"msg-{m['id']}"))
        # 2026-10-09：消息区此前只增不减（卡片写着"保留 200 条"，界面却永久累积 ——
        # 长跑数天会卡顿、内存持续上涨，每条消息的 msg-* tag 也不会被回收）
        if int(chat.index("end-1c").split(".")[0]) > 400:
            chat.delete("1.0", "end-400lines")
            for _t in list(chat.tag_names()):
                if _t.startswith("msg-") and not chat.tag_ranges(_t):
                    chat.tag_delete(_t)
        chat.configure(state="disabled")
        chat.see("end")
    def gui_tick():
        refresh_msgs()
        alert_hit = False
        # 2026-10-09 修复：ALERTS 的排空此前嵌在 EVENTS 循环里 —— 若 gui_tick 恰好在
        # log_event 的两次 put 之间取走 EVENTS（此刻 ALERTS 还是空的），这次告警就滞留，
        # 之后若没有新事件便永远不响铃/不闪任务栏。改为无条件先把 ALERTS 排空。
        while True:
            try:
                ALERTS.get_nowait()
                alert_hit = True
            except queue.Empty:
                break
        while True:
            try:
                ev = EVENTS.get_nowait()
            except queue.Empty:
                break
            log_text.configure(state="normal")
            log_text.insert("1.0", time.strftime("[%H:%M:%S] ") + ev + "\n")
            log_text.delete("201.0", "end")
            log_text.configure(state="disabled")
        if alert_hit and alerts_var.get():
            if winsound:
                try:
                    winsound.MessageBeep(winsound.MB_ICONASTERISK)
                except Exception:
                    pass
            flash_taskbar()
        now = time.time()
        lines = []
        with LOCK:
            for ip, d in sorted(DEVICES.items(), key=lambda kv: -kv[1]["last"]):
                if now - d["last"] < 300:
                    lines.append(f"{ua_plat(d['ua'])}·{ip}")
        dev_cv.itemconfig(dev_txt, text=("  ".join(lines) if lines else "暂无 · 手机扫码即可出现"))
        try:
            frp_status_refresh()
        except Exception:
            pass
        try:
            ticket_tick()      # 临时上传码倒计时 / 自动结束
        except Exception:
            pass
        root.after(700, gui_tick)
    gui_tick()
    root.mainloop()


_SINGLE_LOCK_FH = None


def acquire_single_instance():
    """GUI/双击模式下的单实例保护，返回 True 表示取得锁。

    2026-10-09 新增：此前双击两次会静默起两个实例（端口被占就 +1 换端口继续跑），
    两者共用同一个 共享文件夹 与 feichuan_data/*.json（互相覆盖历史与设置），
    后启动的那个还会把前一个实例正在用的 frpc 当成孤儿清掉。
    做法：data 目录下的锁文件 + 操作系统级文件锁（进程退出/被强杀都会自动释放）。
    `--cli` 模式刻意不加锁，方便同时跑测试脚本或第二个实例做实验。"""
    global _SINGLE_LOCK_FH
    try:
        fh = open(os.path.join(DATA_DIR, "app.lock"), "a+")
    except OSError:
        return True          # 锁文件都建不了就不拦，绝不因为锁导致起不来
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            fh.close()
        except OSError:
            pass
        return False
    _SINGLE_LOCK_FH = fh        # 保持引用，进程存活期间一直持有
    return True


def main():
    global PORT
    cli_mode = "--cli" in ARGS
    if os.name == "nt":
        os.system("")  # 让 Windows 终端支持 ANSI
    # 用 pythonw.exe（无控制台）启动时 sys.stdout/stderr 是 None，任何 print 都会抛
    # AttributeError。先把它们接到日志文件 —— 之后所有输出都留痕，且不会因缺控制台而崩。
    # （2026-10-09：为支持「全 GUI 启动、不弹黑窗口」而加）
    if sys.stdout is None or sys.stderr is None:
        try:
            _logdir = os.path.join(ROOT, "日志")
            os.makedirs(_logdir, exist_ok=True)
            _fh = open(os.path.join(_logdir, "飞传-运行日志.txt"), "a",
                       encoding="utf-8", errors="replace", buffering=1)   # 行缓冲：被强杀也不丢关键行
            _fh.write("\n===== %s 启动（无控制台模式）=====\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
            _fh.flush()
            if sys.stdout is None:
                sys.stdout = _fh
            if sys.stderr is None:
                sys.stderr = _fh
        except OSError:
            pass
    try:
        sys.stdout.reconfigure(errors="replace")   # 重定向到 GBK 管道时 emoji 不至于崩溃
    except Exception:
        pass
    if not cli_mode and not acquire_single_instance():
        print()
        print("  [!] 已经有一个飞传在运行了（同一个共享目录只允许一个实例，")
        print("      否则两个实例会互相覆盖历史与设置，还会互抢 frpc 进程）。")
        print("      想再跑一个：关掉先前那个窗口，或用命令行加 --cli 参数。")
        sys.exit(0)
    _admin_load()   # 载入/首次生成管理员密码
    print()
    print("  ══════════════════════════════════════")
    print("     ⚡ 飞传 · 局域网文件互传站")
    print("  ══════════════════════════════════════")
    print(f"  共享目录：{SHARE}")
    print("  🔓 局域网免密钥：同一 WiFi 内打开网址即可用（无需密钥/连接码）")
    snap = pin_snapshot()
    codes = snap["codes"]

    def _pin_tag(c):
        if c not in RANDOM_PINS:
            return "自定义 · 永久有效"
        left = pin_remaining(c)
        if left is None:
            return "随机 · 永不过期"
        return f"随机 · 剩 {left // 60} 分 {left % 60} 秒"

    if not codes:
        print("  连接码：未开启 · 扫码/输网址即可直连")
    elif len(codes) == 1:
        print(f"  连接码：{codes[0]}   （{_pin_tag(codes[0])}）")
    else:
        print(f"  连接码（{len(codes)} 个，任一个均可进入）：")
        for c in codes:
            print(f"    ➜ {c}   [{_pin_tag(c)}]")
    if RANDOM_PINS:
        print(f"  ⏱ 随机码有效期：{ttl_text()}（用 --pin-ttl 调整，如 --pin-ttl 10 表示 10 分钟）")
    if EXTRA_HOSTS:
        print("  🌐 已信任访问域名（公网穿透，需密钥或连接码）：" + "、".join(sorted(EXTRA_HOSTS)))
        if not codes:
            print("     ⚠ 穿透到公网时强烈建议开启连接码（--pin random），否则知道网址的人都能访问")

    httpd = None
    for p in range(PORT, min(PORT + 20, 65536)):
        try:
            httpd = Server(("0.0.0.0", p), Handler)
            if p != PORT:
                print(f"  ⚠ 端口 {PORT} 已被占用，本次改用 {p}")
            PORT = p
            break
        except (OSError, OverflowError):
            continue
    if httpd is None:
        print("  ❌ 端口都被占用了，请用 --port 指定其他端口")
        sys.exit(1)

    ip_list = lan_ips()
    print("  局域网地址（同一 WiFi 内直接打开即可，无需密钥）：")
    for ip in ip_list:
        print(f"    ➜ http://{ip}:{PORT}/")
    print("  备用地址（带密钥，可分享 / 穿透时使用）：")
    for ip in ip_list:
        print(f"    ➜ http://{ip}:{PORT}/?key={ACCESS_KEY}")
    # 管理后台
    print()
    print("  🛠 管理后台（仅限本机/局域网访问）：")
    for ip in ip_list:
        print(f"    ➜ http://{ip}:{PORT}/admin")
    print(f"     用户名：{ADMIN['user']}")
    if ADMIN_AUTOGEN:
        print(f"     密码：{ADMIN_AUTOGEN}   ← 首次生成，请妥善保存（可用 --admin-pass 指定）")
    else:
        print("     密码：已设置（忘记可用 --admin-pass 重置，或在后台里修改）")
    print()

    # 清理上次被强杀遗留的孤儿 frpc（否则会占着隧道名，启动穿透报 already exists）
    _orphans = frp_kill_orphans()
    if _orphans:
        print(f"  🧹 已清理 {_orphans} 个上次遗留的 frpc 进程")

    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    threading.Thread(target=autoclean_loop, daemon=True).start()
    threading.Thread(target=pin_expiry_loop, daemon=True).start()

    if not cli_mode:
        try:
            run_gui(httpd)   # 阻塞至窗口关闭
            frp_shutdown()
            print("\n  👋 已停止共享，再见！")
            return
        except Exception as e:
            import traceback
            _tb = traceback.format_exc()
            print(f"  ⚠ GUI 启动失败（{e}），回退命令行模式")
            print(_tb)
            # 无控制台（双击 bat 走 pythonw）时用户看不到任何提示 → 弹窗告知
            if getattr(sys, "__stdout__", "x") is None:
                try:
                    import ctypes
                    _last = _tb.strip().splitlines()[-1][:300]
                    ctypes.windll.user32.MessageBoxW(
                        None,
                        "飞传的桌面窗口启动失败，已退回浏览器模式。\n\n"
                        + _last + "\n\n详细日志：日志\\飞传-运行日志.txt",
                        "飞传 · 启动异常", 0x30)
                except Exception:
                    pass

    # 命令行模式
    if not cli_mode:
        print("  （命令行模式 · 手机扫码请看浏览器页面）")
    else:
        print("  （命令行模式）")
    first_ip = ip_list[0] if ip_list else "127.0.0.1"
    threading.Timer(0.8, lambda: webbrowser.open(f"http://{first_ip}:{PORT}")).start()
    print("  按 Ctrl+C 停止共享")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        frp_shutdown()
        print("\n  👋 已停止共享，再见！")


if __name__ == "__main__":
    main()
