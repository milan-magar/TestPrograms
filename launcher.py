"""
App Launcher (PyWebView)
- Add web apps (URL, .html file, or a whole folder) and Python/Tkinter apps (.py).
- apps.json is created and kept up to date automatically next to this file.
- Local web apps are served from a built-in local server, so multi-page sites work.
- Python apps run as separate processes; tile view places their windows (Windows only).
"""
import base64
import http.server
import json
import mimetypes
import shutil
import subprocess
import sys
import threading
import urllib.parse
import uuid
from pathlib import Path

import webview

BASE = Path(__file__).resolve().parent
CONFIG_FILE = BASE / "apps.json"
ICON_DIR = BASE / "icons"
UI_FILE = BASE / "ui" / "index.html"

FRAME_X = 8     # window border width (tile placement tweak)
FRAME_Y = 31    # title bar height (tile placement tweak)


# ---------- local server for web apps ----------

class _Handler(http.server.SimpleHTTPRequestHandler):
    """Serves /<app_id>/<path> from that app's folder."""
    routes = {}  # app_id -> folder path

    def translate_path(self, path):
        missing = str(BASE / "__missing__")
        clean = urllib.parse.unquote(urllib.parse.urlsplit(path).path)
        parts = clean.lstrip("/").split("/", 1)
        root = self.routes.get(parts[0])
        if not root:
            return missing
        rel = parts[1] if len(parts) > 1 else ""
        root_path = Path(root).resolve()
        full = (root_path / rel).resolve()
        try:
            full.relative_to(root_path)
        except ValueError:
            return missing
        return str(full)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, *args):
        pass


def start_static_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1]


# ---------- Windows window helpers ----------

def _windows_for_pid(pid):
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    found = []
    EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def callback(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd) > 0:
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid:
                found.append(hwnd)
        return True

    user32.EnumWindows(EnumProc(callback), 0)
    return found


def _is_url(target):
    return target.startswith(("http://", "https://"))


class Api:
    """Methods here are callable from the UI as window.pywebview.api.<name>()."""

    def __init__(self):
        self._window = None
        self._procs = {}
        self._config = {"version": 1, "apps": []}
        self._port = start_static_server()
        ICON_DIR.mkdir(exist_ok=True)
        self._load_config()
        for app in self._config["apps"]:
            self._register(app)
        self._save_config()

    # ---------- config ----------

    def _load_config(self):
        if CONFIG_FILE.exists():
            try:
                data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                data.setdefault("apps", [])
                self._config = data
            except json.JSONDecodeError:
                CONFIG_FILE.replace(CONFIG_FILE.with_suffix(".broken.json"))

    def _save_config(self):
        CONFIG_FILE.write_text(json.dumps(self._config, indent=2), encoding="utf-8")

    def _find(self, app_id):
        return next((a for a in self._config["apps"] if a["id"] == app_id), None)

    # ---------- web serving ----------

    def _register(self, app):
        if app["type"] == "web" and not _is_url(app["target"]):
            p = Path(app["target"])
            _Handler.routes[app["id"]] = str(p if p.is_dir() else p.parent)

    def _web_src(self, app):
        target = app["target"]
        if _is_url(target):
            return target
        p = Path(target)
        rel = "" if p.is_dir() else urllib.parse.quote(p.name)
        return f"http://127.0.0.1:{self._port}/{app['id']}/{rel}"

    # ---------- icons ----------

    def _icon_data_url(self, rel):
        if not rel:
            return ""
        path = BASE / rel
        if not path.is_file():
            return ""
        mime = mimetypes.guess_type(path.name)[0] or "image/png"
        return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"

    def _store_icon(self, src, app_id):
        if not src:
            return ""
        src_path = Path(src)
        if not src_path.is_file():
            return ""
        dest = ICON_DIR / f"{app_id}{src_path.suffix.lower()}"
        shutil.copy2(src_path, dest)
        return dest.relative_to(BASE).as_posix()

    def _delete_icon(self, app):
        if app.get("icon"):
            (BASE / app["icon"]).unlink(missing_ok=True)

    # ---------- state ----------

    def _prune_procs(self):
        for app_id in list(self._procs):
            if self._procs[app_id].poll() is not None:
                del self._procs[app_id]

    def get_state(self):
        self._prune_procs()
        return {"apps": [
            {**a, "running": a["id"] in self._procs,
             "icon_url": self._icon_data_url(a.get("icon", ""))}
            for a in self._config["apps"]
        ]}

    # ---------- dialogs ----------

    def pick_file(self, kind):
        if kind == "folder":
            result = self._window.create_file_dialog(webview.FOLDER_DIALOG)
            return result[0] if result else None
        filters = {
            "python": ("Python files (*.py)", "All files (*.*)"),
            "web": ("Web pages (*.html;*.htm)", "All files (*.*)"),
            "icon": ("Images (*.png;*.jpg;*.jpeg;*.gif;*.webp;*.ico)", "All files (*.*)"),
            "exe": ("Executables (*.exe)", "All files (*.*)"),
        }[kind]
        result = self._window.create_file_dialog(
            webview.OPEN_DIALOG, allow_multiple=False, file_types=filters
        )
        return result[0] if result else None

    # ---------- app management ----------

    def add_app(self, data):
        name = (data.get("name") or "").strip()
        kind = data.get("kind")
        target = (data.get("target") or "").strip()

        if not name:
            return {"ok": False, "error": "Please enter a name."}

        if kind == "web":
            if not _is_url(target):
                p = Path(target)
                if p.is_dir():
                    if not (p / "index.html").is_file():
                        return {"ok": False, "error": "That folder has no index.html."}
                elif not p.is_file():
                    return {"ok": False, "error": "Enter a URL, or choose an .html file or a folder."}
                target = str(p.resolve())
        elif kind == "python":
            path = Path(target)
            if path.suffix.lower() != ".py" or not path.is_file():
                return {"ok": False, "error": "Choose an existing .py file."}
            target = str(path.resolve())
        else:
            return {"ok": False, "error": "Unknown app type."}

        app_id = uuid.uuid4().hex[:8]
        app = {
            "id": app_id,
            "name": name,
            "type": kind,
            "target": target,
            "interpreter": (data.get("interpreter") or "").strip(),
            "icon": self._store_icon(data.get("icon"), app_id),
        }
        self._config["apps"].append(app)
        self._register(app)
        self._save_config()
        return {"ok": True, "id": app_id}

    def update_icon(self, app_id, path):
        app = self._find(app_id)
        if not app:
            return {"ok": False, "error": "App not found."}
        self._delete_icon(app)
        app["icon"] = self._store_icon(path, app_id)
        self._save_config()
        return {"ok": True}

    def remove_app(self, app_id):
        self.stop_app(app_id)
        app = self._find(app_id)
        if app:
            self._delete_icon(app)
            _Handler.routes.pop(app_id, None)
            self._config["apps"].remove(app)
            self._save_config()
        return {"ok": True}

    # ---------- running apps ----------

    def launch_app(self, app_id):
        app = self._find(app_id)
        if not app:
            return {"ok": False, "error": "App not found."}

        if app["type"] == "web":
            if not _is_url(app["target"]) and not Path(app["target"]).exists():
                return {"ok": False, "error": "That file or folder no longer exists."}
            self._register(app)
            return {"ok": True, "src": self._web_src(app)}

        self._prune_procs()
        if app_id not in self._procs:
            script = Path(app["target"])
            if not script.is_file():
                return {"ok": False, "error": "Script file not found."}
            interpreter = app.get("interpreter") or sys.executable
            try:
                self._procs[app_id] = subprocess.Popen(
                    [interpreter, str(script)], cwd=str(script.parent)
                )
            except OSError as exc:
                return {"ok": False, "error": f"Could not start app: {exc}"}
        return {"ok": True}

    def stop_app(self, app_id):
        proc = self._procs.pop(app_id, None)
        if proc and proc.poll() is None:
            proc.terminate()
        return {"ok": True}

    def arrange(self, rects):
        if sys.platform != "win32":
            return {"ok": False, "error": "Tiling Python app windows is Windows-only for now."}

        import ctypes
        user32 = ctypes.windll.user32

        try:
            win_x, win_y = int(self._window.x), int(self._window.y)
        except Exception:
            win_x, win_y = 0, 0

        self._prune_procs()
        moved = 0
        for app_id, r in rects.items():
            proc = self._procs.get(app_id)
            if not proc:
                continue
            handles = _windows_for_pid(proc.pid)
            if not handles:
                continue
            hwnd = handles[0]
            user32.ShowWindow(hwnd, 9)
            user32.MoveWindow(hwnd, win_x + FRAME_X + int(r["x"]), win_y + FRAME_Y + int(r["y"]),
                              int(r["w"]), int(r["h"]), True)
            moved += 1
        return {"ok": True, "moved": moved}

    def shutdown(self):
        for app_id in list(self._procs):
            self.stop_app(app_id)


def initial_geometry(scale=0.75):
    """Width, height, x, y for a centered window at `scale` of the screen."""
    try:
        screen = webview.screens[0]
        sw, sh = screen.width, screen.height
    except Exception:
        import tkinter as tk
        root = tk.Tk()
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.destroy()
    w, h = int(sw * scale), int(sh * scale)
    return w, h, (sw - w) // 2, (sh - h) // 2


def main():
    api = Api()
    w, h, x, y = initial_geometry(0.75)
    window = webview.create_window(
        "App Launcher", str(UI_FILE), js_api=api,
        width=w, height=h, x=x, y=y, min_size=(800, 500),
    )
    api._window = window
    try:
        webview.start()
    finally:
        api.shutdown()


if __name__ == "__main__":
    main()