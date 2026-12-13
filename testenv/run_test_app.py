"""Starts the Blu-ray Backup app against the fake drive, plus the disc shelf control panel."""
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, "/app")
sys.path.insert(0, "/testenv")
import app
import fakedrive as fd

CONTROL_PORT = int(os.environ.get("CONTROL_PORT", "3002"))
CONTROL_PAGE = Path("/testenv/shelf.html").read_bytes()

app.CAPACITIES = {"25": 64 * fd.MB, "50": 128 * fd.MB, "100": 256 * fd.MB}
banner = (b'<div style="background:#b45309;color:#fff;padding:6px 16px;text-align:center;font:600 14px sans-serif">'
          b'TEST ENVIRONMENT - fake discs. 25/50/100 GB options are 64/128/256 MB. '
          b'Disc shelf: port ' + str(CONTROL_PORT).encode() + b'</div>')
page = app.PAGE.replace(b"<body>", b"<body>" + banner, 1)
for gb, mb in ((b"25", b"64 MB"), (b"50", b"128 MB"), (b"100", b"256 MB")):
    page = page.replace(b'<option value="' + gb + b'">' + gb + b' GB</option>',
                        b'<option value="' + gb + b'">' + mb + b' (test)</option>')
app.PAGE = page


def fake_check_device():
    try:
        os.stat(app.DEVICE)
    except OSError as exc:
        raise RuntimeError(f"Cannot access optical drive {app.DEVICE}: {exc}") from exc


app.check_device = fake_check_device


def disc_label(name):
    if fd.used(name) == 0:
        return ""
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "id"
        result = subprocess.run(["/usr/bin/xorriso", "-osirrox", "on", "-indev", str(fd.image(name)),
                                 "-extract", "/DISC-ID.txt", str(target)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode or not target.exists():
            return "unreadable"
        text = target.read_text(errors="replace")
        match = re.search(r"Backup set: (\S+)\nDisc: (\d+) out of (\d+)", text)
        return f"set {match[1]}, disc {match[2]} of {match[3]}" if match else "unknown contents"


def listing():
    with fd.locked() as state:
        snapshot = json.loads(json.dumps(state))
    for name, disc in snapshot["discs"].items():
        disc["used"] = fd.used(name)
        disc["contents"] = disc_label(name)
    return snapshot


def control(action, data):
    with fd.locked() as state:
        name = data.get("name")
        if action == "create":
            count = int(data.get("count", 1))
            if not 1 <= count <= 20:
                raise ValueError("Create 1-20 discs at a time.")
            for _ in range(count):
                fd.create_disc(state, data.get("type"), int(data.get("capacity_mb", 64)))
            return
        if action == "eject":
            state["inserted"] = None
            return
        if name not in state["discs"]:
            raise ValueError("Unknown disc.")
        disc = state["discs"][name]
        if action == "insert":
            state["inserted"] = name
        elif state["inserted"] == name:
            raise ValueError("Eject the disc first.")
        elif action == "erase":
            if disc["type"] != "BD-RE":
                raise ValueError("Only BD-RE discs can be erased.")
            fd.image(name).write_bytes(b"")
        elif action == "corrupt":
            path = fd.image(name)
            if not path.stat().st_size:
                raise ValueError("The disc is blank.")
            with open(path, "r+b") as file:
                file.seek(min(path.stat().st_size - 1, 1_000_000))
                byte = file.read(1)
                file.seek(-1, 1)
                file.write(bytes([(byte[0] ^ 0xFF) if byte else 0xFF]))
        elif action == "delete":
            del state["discs"][name]
            fd.image(name).unlink(missing_ok=True)
        else:
            raise ValueError("Unknown action.")


class Control(BaseHTTPRequestHandler):
    def reply(self, status, body, kind="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/discs":
            self.reply(200, json.dumps(listing()).encode())
        elif self.path == "/":
            self.reply(200, CONTROL_PAGE, "text/html; charset=utf-8")
        else:
            self.reply(404, b'{"error":"Not found"}')

    def do_POST(self):
        # Require an unambiguous, non-safelisted type; this listener does not allow CORS preflight.
        content_types = self.headers.get_all("Content-Type", [])
        if len(content_types) != 1 or content_types[0].strip().lower() != "application/json":
            self.reply(415, b'{"error":"Content-Type must be application/json"}')
            return
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0")) or 2) or b"{}")
            control(self.path.removeprefix("/api/"), data)
            self.reply(200, b"{}")
        except (ValueError, TypeError, OSError, KeyError) as exc:
            self.reply(400, json.dumps({"error": str(exc)}).encode())

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    with fd.locked() as state:
        fd.seed(state)
    threading.Thread(target=ThreadingHTTPServer(("0.0.0.0", CONTROL_PORT), Control).serve_forever,
                     daemon=True).start()
    app.interrupt_running_backups()
    app.BoundedHTTPServer(("0.0.0.0", app.PORT), app.Handler).serve_forever()
