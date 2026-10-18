# -*- coding: utf-8 -*-
"""飞传 · 局域网传输测速工具（零依赖，单文件）

用途
----
判断「手机 → 电脑」的真实链路速度，分清瓶颈到底在 **WiFi 链路** 还是 **服务端/磁盘**。

用法
----
    python 工具/测速.py            # 默认端口 8899
    python 工具/测速.py 8900       # 指定端口

然后用手机浏览器打开  http://<电脑局域网IP>:8899/  选文件上传（可多选、可设并发）。

记录
----
每次上传都会把**服务端实测**的数据追加到  `日志/测速记录.csv`：
    时间, 来源IP, 文件名, 字节数, 耗时秒, 速度MB/s

为什么用「服务端」测速
----------------------
前端 XHR 的 upload.onprogress 报的是"浏览器把数据交给网卡"的速度，受浏览器缓冲影响会虚高；
服务端测的是"从收到第一个字节到收完最后一个字节"的真实耗时，更能反映链路吞吐。

数据会真的落盘（写入 日志/测速临时/ 后立刻删除），与飞传真实上传行为一致，
所以测出来的速度 = 含磁盘写入的速度（如果你的磁盘比链路快，测出来的就是链路速度）。
"""
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(ROOT, "日志")
TMP_DIR = os.path.join(LOG_DIR, "测速临时")
CSV = os.path.join(LOG_DIR, "测速记录.csv")
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8899
LOCK = threading.Lock()
RECORDS = []          # 本次会话记录（页面展示用）

os.makedirs(LOG_DIR, exist_ok=True)
os.makedirs(TMP_DIR, exist_ok=True)


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("223.5.5.5", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>飞传 · 局域网测速</title>
<style>
  *{margin:0;padding:0;box-sizing:border-box}
  body{font-family:"Microsoft YaHei","PingFang SC",sans-serif;background:#f4f5f9;color:#1a1a2e;
       padding:16px 14px 40px;min-height:100vh}
  .wrap{max-width:720px;margin:0 auto}
  .card{background:#fff;border:1px solid #e6e8f0;border-radius:16px;padding:16px;margin-bottom:14px;
        box-shadow:0 2px 12px rgba(26,26,46,.05)}
  h1{font-size:19px;font-weight:700;margin-bottom:4px}
  .sub{color:#8c8fa6;font-size:12px;margin-bottom:14px;line-height:1.7}
  .box{border:2px dashed #c9cfe0;border-radius:12px;padding:26px 14px;text-align:center;
       background:#f7f8fc;cursor:pointer;transition:.2s}
  .box:hover,.box.over{border-color:#4f8cff;background:#e8f0fe}
  .box .big{font-size:32px}
  .box .t{margin-top:8px;font-size:14px}
  .box .s{margin-top:4px;font-size:12px;color:#8c8fa6}
  .row{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px;align-items:center}
  .btn{border:1px solid transparent;background:#4f8cff;color:#fff;font-weight:600;font-size:13px;
       border-radius:8px;padding:9px 16px;cursor:pointer;font-family:inherit}
  .btn:disabled{opacity:.45;cursor:not-allowed}
  .btn.ghost{background:#f7f8fc;color:#1a1a2e;border-color:#e6e8f0}
  select,input{font-family:inherit;font-size:13px;border:1px solid #e6e8f0;border-radius:8px;
       padding:8px 10px;background:#f7f8fc;color:#1a1a2e;outline:none}
  .item{background:#f7f8fc;border:1px solid #eef0f5;border-radius:10px;padding:10px 12px;margin-top:10px}
  .item .top{display:flex;justify-content:space-between;gap:8px;font-size:13px;font-weight:600}
  .bar{height:6px;border-radius:99px;background:#e6e8f0;margin-top:8px;overflow:hidden}
  .bar i{display:block;height:100%;width:0;background:#4f8cff;border-radius:99px;transition:width .12s}
  .meta{font-size:11px;color:#8c8fa6;margin-top:6px;line-height:1.7}
  .verdict{margin-top:12px;padding:12px 14px;border-radius:12px;font-size:13px;line-height:1.8;display:none}
  .verdict.bad{background:#fdecec;border:1px solid #f6c7c7;display:block}
  .verdict.mid{background:#fdf3e3;border:1px solid #f0d9b5;display:block}
  .verdict.good{background:#e9f9ef;border:1px solid #b9e6c8;display:block}
  table{width:100%;border-collapse:collapse;font-size:12px;margin-top:10px}
  th{text-align:left;color:#8c8fa6;font-size:11px;font-weight:600;padding:7px 6px;border-bottom:1px solid #e6e8f0}
  td{padding:7px 6px;border-bottom:1px solid #eef0f5}
  .mono{font-family:Consolas,monospace}
  .hidden{display:none}
</style></head><body><div class="wrap">
  <div class="card">
    <h1>📶 飞传 · 局域网测速</h1>
    <div class="sub">
      手机打开本页 → 选个大文件上传（建议 ≥50MB，越大多轮越准）。<br>
      服务端会记录**真实接收速度**到 <span class="mono">日志/测速记录.csv</span>。<br>
      建议每档测 2~3 次，并把手机连 2.4G / 5G 各测一轮做对比。
    </div>
    <div class="box" id="box">
      <div class="big">📁⬆️</div>
      <div class="t">点击选择文件，或把文件拖到这里</div>
      <div class="s">可多选 · 文件不会被保留（测完即删）</div>
    </div>
    <input type="file" id="fin" multiple class="hidden">
    <div class="row">
      <label style="font-size:12px;color:#8c8fa6">并发</label>
      <select id="conc"><option value="1">1（单文件，看单连接上限）</option>
        <option value="2">2</option><option value="3" selected>3（多文件，看总吞吐）</option></select>
      <button class="btn ghost" id="clear">清空本次结果</button>
      <button class="btn ghost" id="refresh">刷新历史</button>
    </div>
    <div class="verdict" id="verdict"></div>
    <div id="list"></div>
  </div>
  <div class="card">
    <h1 style="font-size:15px">📊 本次会话记录</h1>
    <div class="sub" style="margin:8px 0 0">服务端实测（含磁盘写入）</div>
    <div id="hist"><div class="meta">还没有记录</div></div>
  </div>
</div>
<script>
const $ = id => document.getElementById(id);
const human = b => b >= 1<<30 ? (b/(1<<30)).toFixed(2)+' GB'
                 : b >= 1<<20 ? (b/(1<<20)).toFixed(1)+' MB' : (b/1024).toFixed(0)+' KB';
function showVerdict(v) {
  const el = $('verdict');
  if (v == null) { el.className = 'verdict'; el.textContent = ''; return; }
  let cls, txt;
  if (v < 12) { cls='bad'; txt=`≈ ${v.toFixed(1)} MB/s —— 这是 **2.4GHz WiFi** 的典型上限（或 5G 信号很弱）。想更快必须让手机连 5G 频段。`; }
  else if (v < 30) { cls='mid'; txt=`≈ ${v.toFixed(1)} MB/s —— 5G WiFi 的中低档（信号一般/隔着墙/路由器 2x2）。`; }
  else { cls='good'; txt=`≈ ${v.toFixed(1)} MB/s —— 链路不错，已经接近这台的实用上限。`; }
  el.className = 'verdict ' + cls;
  el.innerHTML = txt.replace(/\*\*(.+?)\*\*/g, '<b>$1</b>');
}
function pick(files) {
  if (!files.length) return;
  const conc = +$('conc').value;
  const list = Array.from(files), speeds = [];
  let idx = 0;
  const worker = async () => {
    while (idx < list.length) {
      const f = list[idx++];
      const mbps = await one(f);
      if (mbps != null) speeds.push(mbps);
      if (speeds.length) showVerdict(speeds.reduce((a,b)=>a+b,0)/speeds.length);
    }
  };
  for (let k = 0; k < Math.min(conc, list.length); k++) worker();
}
function one(f) {
  return new Promise(resolve => {
    const item = document.createElement('div');
    item.className = 'item';
    item.innerHTML = `<div class="top"><span>${f.name}</span><span class="pct">0%</span></div>
      <div class="bar"><i></i></div><div class="meta">准备中…</div>`;
    $('list').prepend(item);
    const pctEl = item.querySelector('.pct'), barEl = item.querySelector('.bar i'), metaEl = item.querySelector('.meta');
    const t0 = performance.now();
    let lastT = t0, lastL = 0;
    const xhr = new XMLHttpRequest();
    xhr.open('PUT', '/up/' + encodeURIComponent(f.name));
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.upload.onprogress = e => {
      const pct = Math.min(100, Math.round(e.loaded / f.size * 100));
      pctEl.textContent = pct + '%';
      barEl.style.width = pct + '%';
      const now = performance.now();
      if (now - lastT > 400) {
        const sp = (e.loaded - lastL) / ((now - lastT) / 1000);
        metaEl.textContent = '上传中 · ' + human(sp) + '/s · ' + human(e.loaded) + ' / ' + human(f.size);
        lastL = e.loaded; lastT = now;
      }
    };
    xhr.onload = () => {
      let j = {};
      try { j = JSON.parse(xhr.responseText); } catch (e) {}
      if (j.serverMbps != null) {
        pctEl.textContent = '✅';
        barEl.style.width = '100%';
        metaEl.innerHTML = `服务端实测 <b>${j.serverMbps.toFixed(1)} MB/s</b> · 耗时 ${j.secs.toFixed(2)}s · ${human(f.size)}`;
        addHist(j);
        resolve(j.serverMbps);
      } else {
        pctEl.textContent = '⚠'; metaEl.textContent = '服务端未返回速度：' + xhr.responseText.slice(0, 120);
        resolve(null);
      }
    };
    xhr.onerror = () => { pctEl.textContent = '✗'; metaEl.textContent = '上传失败（网络中断？）'; resolve(null); };
    xhr.send(f);
  });
}
function addHist(j) {
  const box = $('hist');
  if (box.dataset.empty !== '0') { box.innerHTML = ''; box.dataset.empty = '0'; }
  const tr = document.createElement('div');
  tr.className = 'meta';
  tr.innerHTML = `<span class="mono">${j.ts}</span> · ${j.name} · ${human(j.bytes)} · ` +
                 `<b>${j.serverMbps.toFixed(1)} MB/s</b> · ${j.secs.toFixed(2)}s`;
  box.prepend(tr);
}
$('box').onclick = () => $('fin').click();
$('fin').onchange = e => pick(e.target.files);
['dragenter','dragover'].forEach(ev => $('box').addEventListener(ev, e => {
  e.preventDefault(); $('box').classList.add('over'); }));
['dragleave','drop'].forEach(ev => $('box').addEventListener(ev, e => {
  e.preventDefault(); $('box').classList.remove('over'); }));
$('box').addEventListener('drop', e => pick(e.dataTransfer.files));
$('clear').onclick = () => { $('list').innerHTML = ''; $('verdict').className = 'verdict'; };
$('refresh').onclick = async () => {
  const r = await fetch('/api/records'); const j = await r.json();
  $('hist').innerHTML = ''; $('hist').dataset.empty = '0';
  j.records.slice().reverse().forEach(addHist);
};
</script></body></html>
"""


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FeiChuanBench/1.0"

    def log_message(self, fmt, *args):
        pass                      # 静音，避免刷屏

    def _send(self, body, ctype="application/json; charset=utf-8"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = urlparse(self.path).path
        if p in ("/", "/index.html"):
            self._send(PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif p == "/api/records":
            import json
            with LOCK:
                data = list(RECORDS)
            self._send(json.dumps({"records": data}, ensure_ascii=False).encode("utf-8"))
        else:
            self.send_error(404)

    def do_PUT(self):
        import json
        name = unquote(urlparse(self.path).path[4:]) or "unknown"   # "/up/<name>"
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.send_error(400)
            return
        ip = self.client_address[0]
        tmp = os.path.join(TMP_DIR, "bench_%d_%d.bin" % (int(time.time() * 1000), threading.get_ident()))
        CH = 1024 * 1024
        got = 0
        t0 = time.time()
        try:
            with open(tmp, "wb", buffering=CH) as f:
                while got < size:
                    chunk = self.rfile.read(min(CH, size - got))
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                f.flush()
                os.fsync(f.fileno())
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        dt = max(0.001, time.time() - t0)
        mbs = got / dt / 1024 / 1024
        rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "ip": ip, "name": name,
               "bytes": got, "secs": round(dt, 3), "serverMbps": round(mbs, 1)}
        with LOCK:
            RECORDS.append(rec)
            need_head = not os.path.exists(CSV)
            try:
                with open(CSV, "a", encoding="utf-8-sig", newline="") as f:
                    if need_head:
                        f.write("时间,来源IP,文件名,字节数,耗时秒,速度MB/s\n")
                    f.write("%s,%s,%s,%d,%.3f,%.1f\n"
                            % (rec["ts"], ip, name, got, dt, mbs))
            except OSError as e:
                print("  ⚠ 写日志失败：", e)
        print("  %s  %-15s %8.1f MB/s  %6.2fs  %s" % (rec["ts"], ip, mbs, dt, name))
        self._send(json.dumps({"ok": True, "serverMbps": round(mbs, 1),
                               "secs": round(dt, 3), "bytes": got, "ts": rec["ts"],
                               "name": name}, ensure_ascii=False).encode("utf-8"))


def main():
    ip = lan_ip()
    print("=" * 64)
    print("  飞传 · 局域网测速")
    print("=" * 64)
    print("  手机浏览器打开：  http://%s:%d/" % (ip, PORT))
    print("  日志记录：        %s" % CSV)
    print()
    print("  建议：先连 2.4G 测 2~3 次，再连 5G 测 2~3 次，然后把这行日志发我：")
    print("        %s" % CSV)
    print("  按 Ctrl+C 停止")
    print("=" * 64)
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    httpd.daemon_threads = True
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n  已停止")
    finally:
        try:
            os.rmdir(TMP_DIR)
        except OSError:
            pass


if __name__ == "__main__":
    main()
