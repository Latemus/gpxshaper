"""Local web server: serves the viewer and runs searches in the background.

Only binds to 127.0.0.1. One search runs at a time; loaded map networks are
kept in memory so repeat searches in the same area are fast.
"""
import json
import re
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .export import VIEWER, list_runs
from .geocode import geocode
from .pipeline import DEFAULTS, Cancelled, GraphCache, normalise, run_search
from .planner import Planner, Superseded
from .shapes import SHAPES

CONTENT_TYPES = {".js": "application/javascript; charset=utf-8", ".json": "application/json; charset=utf-8",
                 ".gpx": "application/gpx+xml", ".html": "text/html; charset=utf-8"}


class JobRunner:
    def __init__(self, out: Path):
        self.out = out
        self.lock = threading.Lock()
        self.cache = GraphCache(size=2)
        self.job = None
        self.counter = 0

    def snapshot(self):
        with self.lock:
            return dict(self.job, log=list(self.job["log"])) if self.job else None

    def start(self, params: dict):
        p = normalise(params)  # validate before starting; raises ValueError
        with self.lock:
            if self.job and self.job["state"] == "running":
                raise RuntimeError("A search is already running")
            self.counter += 1
            self.job = {"id": self.counter, "state": "running", "progress": 0.0, "message": "Starting",
                        "log": [], "run_id": None, "error": None, "started": time.time(),
                        "cancel": False, "params": p}
        threading.Thread(target=self._work, args=(self.job,), daemon=True).start()
        return self.snapshot()

    def cancel(self):
        with self.lock:
            if self.job and self.job["state"] == "running":
                self.job["cancel"] = True
                self.job["message"] = "Cancelling…"

    def _work(self, job):
        def progress(f, msg):
            with self.lock:
                job["progress"], job["message"] = f, msg
                job["log"].append(f"{time.time() - job['started']:5.0f}s  {msg}")
            print(f"[search {job['id']}] {msg}")

        try:
            run = run_search(job["params"], self.out, progress=progress,
                             should_cancel=lambda: job["cancel"], graph_cache=self.cache)
            with self.lock:
                job.update(state="done", run_id=run["id"], progress=1.0)
        except Cancelled:
            with self.lock:
                job.update(state="cancelled", message="Search cancelled")
        except (Exception, SystemExit) as e:  # report to the page (SystemExit: lookup failures)
            traceback.print_exc()
            with self.lock:
                job.update(state="error", error=str(e) or type(e).__name__, message="Search failed")


PLAN_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def list_plans(plans_dir: Path) -> list:
    items = []
    for f in plans_dir.glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        items.append({"id": d.get("id"), "name": d.get("name"), "updated": d.get("updated"),
                      "options": [{"name": o.get("name"), "color": o.get("color"),
                                   "length_km": (o.get("result") or {}).get("length_km")}
                                  for o in d.get("options", [])]})
    items.sort(key=lambda d: d.get("updated") or "", reverse=True)
    return items


def make_handler(out: Path, runner: JobRunner, planner: Planner):
    runs_dir = (out / "runs").resolve()
    plans_dir = out / "plans"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # keep the console for search progress
            pass

        def _send(self, code, body: bytes, ctype="application/json; charset=utf-8", extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data, code=200):
            self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"))

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def do_GET(self):
            url = urlparse(self.path)
            path = url.path
            if path in ("/", "/index.html"):
                return self._send(200, VIEWER.read_bytes(), CONTENT_TYPES[".html"])
            if path == "/api/status":
                job = runner.snapshot()
                if job:
                    job.pop("params", None)
                return self._json({"server": True, "shapes": list(SHAPES),
                                   "defaults": DEFAULTS, "job": job})
            if path == "/api/runs":
                return self._json(list_runs(out))
            if path == "/api/job":
                job = runner.snapshot()
                if job:
                    job.pop("params", None)
                return self._json(job)
            if path == "/api/geocode":
                q = parse_qs(url.query)
                try:
                    lat, lon, name = geocode(q.get("q", [""])[0] or None, q.get("postcode", [None])[0],
                                             q.get("country", ["fi"])[0])
                    return self._json({"lat": lat, "lon": lon, "name": name})
                except SystemExit as e:
                    return self._json({"error": str(e)}, 404)
                except Exception as e:
                    return self._json({"error": f"Lookup failed: {e}"}, 502)
            if path == "/api/plans":
                return self._json(list_plans(plans_dir))
            if path.startswith("/api/plans/"):
                pid = path.rsplit("/", 1)[1]
                f = plans_dir / f"{pid}.json"
                if not PLAN_ID.match(pid) or not f.is_file():
                    return self._json({"error": "plan not found"}, 404)
                return self._send(200, f.read_bytes())
            if path.startswith("/runs/"):
                target = (out / path.lstrip("/")).resolve()
                if runs_dir not in target.parents or not target.is_file():
                    return self._json({"error": "not found"}, 404)
                extra = {"Content-Disposition": f'attachment; filename="{target.name}"'} \
                    if target.suffix == ".gpx" else None
                return self._send(200, target.read_bytes(),
                                  CONTENT_TYPES.get(target.suffix, "application/octet-stream"), extra)
            self._json({"error": "not found"}, 404)

        def do_POST(self):
            path = urlparse(self.path).path
            if path == "/api/search":
                try:
                    return self._json(runner.start(self._body()))
                except (ValueError, TypeError) as e:
                    return self._json({"error": f"Invalid settings: {e}"}, 400)
                except RuntimeError as e:
                    return self._json({"error": str(e)}, 409)
            if path == "/api/plan/route":
                try:
                    return self._json(planner.plan(self._body()))
                except Superseded:
                    return self._json({"error": "superseded by a newer edit", "superseded": True}, 409)
                except (ValueError, TypeError, KeyError) as e:
                    return self._json({"error": f"Invalid sketch: {e}"}, 400)
                except Exception as e:
                    traceback.print_exc()
                    return self._json({"error": f"Planning failed: {e}"}, 500)
            if path.startswith("/api/plans/"):
                pid = path.rsplit("/", 1)[1]
                if not PLAN_ID.match(pid):
                    return self._json({"error": "bad plan id"}, 400)
                body = self._body()
                if not isinstance(body, dict) or not isinstance(body.get("options"), list):
                    return self._json({"error": "plan needs an options list"}, 400)
                body["id"] = pid
                plans_dir.mkdir(parents=True, exist_ok=True)
                (plans_dir / f"{pid}.json").write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
                return self._json({"ok": True, "id": pid})
            if path == "/api/job/cancel":
                runner.cancel()
                return self._json(runner.snapshot())
            self._json({"error": "not found"}, 404)

        def do_DELETE(self):
            path = urlparse(self.path).path
            pid = path.rsplit("/", 1)[1] if path.startswith("/api/plans/") else ""
            f = plans_dir / f"{pid}.json"
            if not PLAN_ID.match(pid) or not f.is_file():
                return self._json({"error": "plan not found"}, 404)
            f.unlink()
            return self._json({"ok": True})

    return Handler


def serve(out: Path, port: int = 8765, open_browser: bool = True):
    out.mkdir(parents=True, exist_ok=True)
    (out / "runs").mkdir(exist_ok=True)
    runner = JobRunner(out)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(out, runner, Planner()))
    url = f"http://localhost:{port}/"
    print(f"gpxshaper running at {url}  (Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")
    finally:
        httpd.server_close()
