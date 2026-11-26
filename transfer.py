#!/usr/bin/env python3
"""Local Wi-Fi photo/video transfer between a Windows PC and an iPhone.

Files are copied byte for byte: nothing is decoded, resized or re-encoded.
Uses only the Python standard library (Python 3.8+).
"""
import html
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import sys
import threading
import time
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

BASE = Path(__file__).resolve().parent
RECEIVED = BASE / "Received"  # iPhone -> PC
SEND = BASE / "Send"          # PC -> iPhone
PORT = 8000
CHUNK = 1024 * 1024
MAX_PIN_TRIES = 10

PIN = f"{secrets.randbelow(10 ** 6):06d}"
SESSION = secrets.token_urlsafe(32)
failed_tries = 0
pin_lock = threading.Lock()
save_lock = threading.Lock()

RESERVED = {"CON", "PRN", "AUX", "NUL",
            *(f"COM{i}" for i in range(1, 10)),
            *(f"LPT{i}" for i in range(1, 10))}

STYLE = """
:root{color-scheme:light dark}
*{box-sizing:border-box}
body{font-family:-apple-system,"Segoe UI",Tahoma,sans-serif;max-width:34rem;margin:0 auto;padding:1rem;line-height:1.8}
h1{font-size:1.4rem}h2{font-size:1.1rem;margin-top:0}
section{border:1px solid #8886;border-radius:14px;padding:1rem;margin-bottom:1rem}
button,.btn{display:block;width:100%;font:inherit;font-weight:600;text-align:center;background:#0a6cff;color:#fff;border:0;border-radius:10px;padding:.7rem;cursor:pointer}
input[type=password]{width:100%;font-size:1.5rem;text-align:center;padding:.5rem;margin-bottom:.7rem;border-radius:10px;border:1px solid #8888}
input[type=file]{display:none}
ul{list-style:none;padding:0}li{border-bottom:1px solid #8884;padding:.5rem 0;overflow-wrap:anywhere}
progress{width:100%}small{opacity:.75}.err{color:#e5484d}.ok{color:#2f9e55}
bdi{direction:ltr}
"""

LOGIN_PAGE = """<!doctype html><html lang="fa" dir="rtl"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>انتقال فایل</title><style>%s</style>
<h1>انتقال عکس و ویدیو</h1>
<section><form method="post" action="/login">
<p>رمز ۶ رقمی را که روی کمپیوتر نشان داده شده وارد کنید:</p>
<input type="password" name="pin" inputmode="numeric" maxlength="6" autocomplete="off" required>
<button>ورود</button></form><p class="err">%s</p></section></html>"""

MAIN_PAGE = """<!doctype html><html lang="fa" dir="rtl"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>انتقال فایل</title><style>%s</style>
<h1>انتقال عکس و ویدیو</h1>
<section>
<h2>آیفون ← کمپیوتر</h2>
<p><small>برای کیفیت کاملاً اصلی: اول در Photos گزینه <bdi>Share → Save to Files</bdi> را بزنید، سپس این‌جا <bdi>Choose File</bdi> را انتخاب کنید.<br>
اگر از <bdi>Photo Library</bdi> انتخاب می‌کنید: بالای صفحه <bdi>Options → Current</bdi> را بزنید.</small></p>
<label class="btn">انتخاب فایل‌ها<input id="pick" type="file" multiple></label>
<p id="summary"></p>
<ul id="uploads"></ul>
<p><small>تا تمام شدن انتقال، Safari را باز و صفحه آیفون را روشن نگه دارید.</small></p>
</section>
<section>
<h2>کمپیوتر ← آیفون</h2>
<p><small>فایل‌ها را در پوشه <bdi>Send</bdi> روی کمپیوتر بگذارید. بعد از دانلود، در برنامه Files فایل را باز کنید و <bdi>Share → Save Image / Save Video</bdi> را بزنید.</small></p>
<button id="refresh">تازه‌سازی فهرست</button>
<ul id="files"></ul>
</section>
<script>
const $ = id => document.getElementById(id);
const size = n => n >= 1e9 ? (n/1e9).toFixed(2)+' GB' : n >= 1e6 ? (n/1e6).toFixed(1)+' MB' : Math.ceil(n/1e3)+' KB';
const queue = []; let busy = false, done = 0, failed = 0;

function row(file) {
  const li = document.createElement('li'), name = document.createElement('bdi'),
        bar = document.createElement('progress'), state = document.createElement('div');
  name.textContent = file.name + ' (' + size(file.size) + ')';
  bar.max = 1; bar.value = 0; state.textContent = 'در نوبت';
  li.append(name, bar, state); $('uploads').append(li);
  return {file, li, bar, state};
}

function send(item) {
  return new Promise(resolve => {
    const x = new XMLHttpRequest();
    x.open('POST', '/upload?name=' + encodeURIComponent(item.file.name) + '&mtime=' + item.file.lastModified);
    x.upload.onprogress = e => {
      if (!e.lengthComputable) return;
      item.bar.value = e.loaded / e.total;
      item.state.textContent = Math.floor(100 * e.loaded / e.total) + '%%';
    };
    const fail = msg => {
      failed++; item.state.className = 'err'; item.state.textContent = 'ناموفق: ' + msg;
      const again = document.createElement('button');
      again.textContent = 'تلاش دوباره';
      again.onclick = () => { again.remove(); failed--; item.state.className = ''; queue.push(item); run(); };
      item.li.append(again); resolve();
    };
    x.onload = () => {
      if (x.status === 401) { location.reload(); return; }
      let r = {}; try { r = JSON.parse(x.responseText); } catch (e) {}
      if (x.status === 200 && r.size === item.file.size) {
        done++; item.bar.value = 1; item.state.className = 'ok';
        item.state.textContent = 'ذخیره شد، همه ' + r.size.toLocaleString('en') + ' بایت رسید';
        resolve();
      } else fail(r.error || ('خطا ' + x.status));
    };
    x.onerror = () => fail('اتصال قطع شد');
    x.send(item.file);
  });
}

async function run() {
  if (busy) return; busy = true;
  while (queue.length) {
    await send(queue.shift());
    $('summary').textContent = 'موفق: ' + done + ' | ناموفق: ' + failed + ' | باقی‌مانده: ' + queue.length;
  }
  busy = false;
}

$('pick').onchange = e => { for (const f of e.target.files) queue.push(row(f)); e.target.value = ''; run(); };
window.onbeforeunload = e => { if (busy) { e.preventDefault(); e.returnValue = ''; } };

async function loadFiles() {
  const list = $('files');
  try {
    const r = await fetch('/files', {cache: 'no-store'});
    if (r.status === 401) { location.reload(); return; }
    const files = await r.json();
    list.textContent = files.length ? '' : 'پوشه Send خالی است.';
    for (const f of files) {
      const li = document.createElement('li'), a = document.createElement('a'), b = document.createElement('bdi');
      a.href = '/download/' + encodeURIComponent(f.name);
      b.textContent = f.name + ' (' + size(f.size) + ')';
      a.append(b); li.append(a); list.append(li);
    }
  } catch (e) { list.textContent = 'اتصال به کمپیوتر برقرار نشد.'; }
}
$('refresh').onclick = loadFiles; loadFiles();
</script></html>"""


def safe_name(raw):
    """Turn a client-supplied name into a harmless Windows file name."""
    name = raw.replace("\\", "/").split("/")[-1]
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip().rstrip(". ").lstrip(".")
    if not name:
        name = "file"
    stem, ext = os.path.splitext(name)
    if stem.split(".")[0].strip().upper() in RESERVED:
        stem = "_" + stem
    return stem[:150] + ext[:20]


def unique_path(folder, name):
    stem, ext = os.path.splitext(name)
    path, i = folder / name, 1
    while path.exists():
        path = folder / f"{stem} ({i}){ext}"
        i += 1
    return path


def send_files():
    return {p.name: p for p in SEND.iterdir()
            if p.is_file() and not p.is_symlink() and not p.name.startswith(".")
            and p.name.lower() not in ("desktop.ini", "thumbs.db")}


def parse_range(header, total):
    """Return (start, end), None for 'send everything', or False if unsatisfiable."""
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", header or "")
    if not m or m.groups() == ("", ""):
        return None
    first, last = m.groups()
    if first == "":  # suffix range: the last N bytes
        start, end = max(total - int(last), 0), total - 1
    else:
        start = int(first)
        end = min(int(last), total - 1) if last else total - 1
    return (start, end) if start <= end else False


class Handler(BaseHTTPRequestHandler):
    server_version = "LocalTransfer"
    timeout = 120  # drop connections that stall

    def log_message(self, *args):
        pass

    # ---------- helpers ----------
    def reply(self, status, body=b"", ctype="text/html; charset=utf-8", headers=()):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def reply_json(self, status, data):
        self.reply(status, json.dumps(data), "application/json; charset=utf-8")

    def allowed(self):
        """Only local-network clients, addressed by IP (blocks DNS rebinding)."""
        try:
            client = ipaddress.ip_address(self.client_address[0])
            host = urlsplit("//" + self.headers.get("Host", "")).hostname or ""
            if host != "localhost":
                ipaddress.ip_address(host)
        except ValueError:
            return False
        return client.is_private or client.is_loopback or client.is_link_local

    def logged_in(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return False
        morsel = cookie.get("session")
        return bool(morsel) and secrets.compare_digest(morsel.value.encode(), SESSION.encode())

    # ---------- GET ----------
    def do_GET(self):
        if not self.allowed():
            return self.reply(HTTPStatus.FORBIDDEN, "Forbidden")
        path = urlsplit(self.path).path
        if path == "/":
            page = MAIN_PAGE % STYLE if self.logged_in() else LOGIN_PAGE % (STYLE, "")
            return self.reply(200, page)
        if not self.logged_in():
            return self.reply_json(401, {"error": "login required"})
        if path == "/files":
            files = []
            for name, p in sorted(send_files().items()):
                files.append({"name": name, "size": p.stat().st_size})
            return self.reply_json(200, files)
        if path.startswith("/download/"):
            return self.download(unquote(path[len("/download/"):]))
        self.reply(404, "Not found")

    do_HEAD = do_GET

    def download(self, name):
        path = send_files().get(name)  # exact match only: no path traversal
        if path is None:
            return self.reply(404, "Not found")
        with path.open("rb") as f:
            total = os.fstat(f.fileno()).st_size
            rng = parse_range(self.headers.get("Range"), total)
            if rng is False:
                return self.reply(416, headers=[("Content-Range", f"bytes */{total}")])
            start, end = rng if rng else (0, total - 1)
            length = end - start + 1
            self.send_response(206 if rng else 200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            if rng:
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''" + quote(name, safe=""))
            self.end_headers()
            if self.command == "HEAD":
                return
            f.seek(start)
            try:
                while length > 0:
                    data = f.read(min(CHUNK, length))
                    if not data:
                        break
                    self.wfile.write(data)
                    length -= len(data)
            except OSError:
                pass  # the phone cancelled the download

    # ---------- POST ----------
    def do_POST(self):
        if not self.allowed():
            return self.reply(HTTPStatus.FORBIDDEN, "Forbidden")
        url = urlsplit(self.path)
        if url.path == "/login":
            return self.login()
        if url.path == "/upload":
            if not self.logged_in():
                return self.reply_json(401, {"error": "login required"})
            return self.upload(parse_qs(url.query))
        self.reply(404, "Not found")

    def login(self):
        global failed_tries
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if not 0 <= length <= 1000:
            return self.reply(400, "Bad request")
        form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        guess = form.get("pin", [""])[0].strip()
        # Persian / Arabic keyboard digits -> ASCII
        guess = guess.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "0123456789" * 2))
        with pin_lock:
            if failed_tries >= MAX_PIN_TRIES:
                message = "تلاش‌های اشتباه زیاد شد. برنامه را روی کمپیوتر ببندید و دوباره باز کنید."
            elif secrets.compare_digest(guess.encode(), PIN.encode()):
                failed_tries = 0
                cookie = f"session={SESSION}; HttpOnly; SameSite=Strict; Path=/"
                return self.reply(303, headers=[("Location", "/"), ("Set-Cookie", cookie)])
            else:
                failed_tries += 1
                message = "رمز اشتباه است."
        self.reply(403, LOGIN_PAGE % (STYLE, html.escape(message)))

    def upload(self, query):
        try:
            length = int(self.headers["Content-Length"])
            if length < 0:
                raise ValueError
        except (TypeError, ValueError):
            return self.reply_json(411, {"error": "missing file size"})
        if length > shutil.disk_usage(RECEIVED).free:
            self.close_connection = True
            return self.reply_json(507, {"error": "فضای دیسک کمپیوتر کافی نیست"})

        name = safe_name(query.get("name", ["file"])[0])
        temp = RECEIVED / f".{secrets.token_hex(8)}.part"
        try:
            remaining = length
            with temp.open("xb") as out:
                while remaining:
                    data = self.rfile.read(min(CHUNK, remaining))
                    if not data:
                        raise ConnectionError("upload interrupted")
                    out.write(data)
                    remaining -= len(data)
            try:  # keep the original modification date when the phone sends it
                mtime = int(query["mtime"][0]) / 1000
                if 0 < mtime < time.time() + 86400:
                    os.utime(temp, (mtime, mtime))
            except (KeyError, ValueError, OverflowError, OSError):
                pass
            with save_lock:  # never overwrite an existing file
                final = unique_path(RECEIVED, name)
                temp.rename(final)
        except OSError as error:
            print(f"  FAILED  {name}: {error}")
            self.close_connection = True
            try:
                self.reply_json(500, {"error": "انتقال ناتمام ماند"})
            except OSError:
                pass
            return
        finally:
            if temp.exists():
                temp.unlink()
        print(f"  Received  {final.name}  ({length:,} bytes)")
        self.reply_json(200, {"name": final.name, "size": length})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows, address reuse would let two copies share one port.
    allow_reuse_address = os.name != "nt"


def local_addresses():
    found = []
    try:  # the address of the default network adapter (no data is sent)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            found.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        found += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    return [ip for ip in dict.fromkeys(found) if not ip.startswith(("127.", "169.254."))]


def main():
    RECEIVED.mkdir(exist_ok=True)
    SEND.mkdir(exist_ok=True)
    for port in range(PORT, PORT + 20):
        try:
            server = Server(("0.0.0.0", port), Handler)
            break
        except OSError:
            continue
    else:
        sys.exit("No free port found.")

    addresses = local_addresses()
    print("\n  iPhone <-> PC transfer is running\n")
    if addresses:
        print("  1) Open this address in Safari on your iPhone (same Wi-Fi):")
        for ip in addresses:
            print(f"       http://{ip}:{port}")
    else:
        print("  No network found. Connect to Wi-Fi and start the program again.")
    print(f"\n  2) Enter this PIN:  {PIN}\n")
    print(f"  Files from iPhone are saved in:  {RECEIVED}")
    print(f"  Put files for the iPhone in:     {SEND}")
    print("\n  Close this window or press Ctrl+C to stop.\n", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  Stopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
