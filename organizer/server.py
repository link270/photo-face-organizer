"""Loopback-only HTTP interface for a single local catalog."""

import io
import json
import re
import sqlite3
import sys
import threading
import webbrowser
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image, ImageOps

from .catalog import Catalog
from .library import report_bytes, scan_library, scan_summary


STATIC = Path(__file__).with_name("static")
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/guided.js": ("guided.js", "text/javascript; charset=utf-8"),
    "/regroup.js": ("regroup.js", "text/javascript; charset=utf-8"),
    "/photo-review.js": ("photo-review.js", "text/javascript; charset=utf-8"),
}


class ReviewServer(ThreadingHTTPServer):
    def __init__(self, database, models, port):
        self.database = database.resolve()
        self.models = models.resolve()
        self.state_lock = threading.Lock()
        self.scan_state = {"running": False, "message": "", "error": None}
        with closing(Catalog(self.database)):
            pass
        super().__init__(("127.0.0.1", port), Handler)

    def progress(self, message):
        with self.state_lock:
            self.scan_state["message"] = message

    def start_scan(self, root):
        with self.state_lock:
            if self.scan_state["running"]:
                raise ValueError("A scan is already running.")
            self.scan_state = {"running": True, "message": "Starting scan…", "error": None}
        threading.Thread(target=self.run_scan, args=(root,), daemon=True).start()

    def run_scan(self, root):
        message = "Scan stopped."
        error = None
        try:
            result = scan_library(self.database, self.models, root, self.progress)
            message = scan_summary(result)
            if result.errors:
                error = "\n".join(result.errors[:5])
                if len(result.errors) > 5:
                    error += f"\n{len(result.errors) - 5} additional issues. See terminal for details."
                for issue in result.errors:
                    print(issue, file=sys.stderr)
        except Exception as exc:
            error = str(exc)
        finally:
            with self.state_lock:
                self.scan_state = {"running": False, "message": message, "error": error}


def preview(path, max_edge=2048):
    # Send a browser-compatible preview even when the source is HEIC or TIFF.
    with Image.open(path) as source:
        source.thumbnail((max_edge, max_edge))
        rgb = ImageOps.exif_transpose(source).convert("RGB")
        output = io.BytesIO()
        rgb.save(output, "JPEG", quality=87, exif=b"")
        return output.getvalue()


class Handler(BaseHTTPRequestHandler):
    server: ReviewServer

    def log_message(self, fmt, *args):
        # Polling, thumbnail IDs and personal folder names do not need a log.
        pass

    def send_data(self, data, content_type, status=200, filename=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(data)

    def json(self, value, status=200):
        self.send_data(json.dumps(value).encode(), "application/json", status)

    def dispatch(self, post):
        try:
            host = self.headers.get("Host", "")
            hosts = {f"{name}:{self.server.server_port}" for name in ("localhost", "127.0.0.1")}
            origin = self.headers.get("Origin")
            if host not in hosts or (origin and origin != "http://" + host):
                self.json({"error": "Open the review screen at its local address."}, 403)
                return
            path = urlsplit(self.path).path
            if not post and path in ASSETS:
                asset, content_type = ASSETS[path]
                self.send_data((STATIC / asset).read_bytes(), content_type)
                return
            with closing(Catalog(self.server.database)) as catalog:
                if post:
                    self.mutate(catalog, path)
                else:
                    self.read(catalog, path)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except (FileNotFoundError, KeyError):
            self.json({"error": "This photo or group is no longer available."}, 404)
        except (ValueError, TypeError, OverflowError, Image.DecompressionBombError) as exc:
            self.json({"error": str(exc)}, 400)
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            self.json({"error": str(exc)}, 500)

    def do_GET(self):
        self.dispatch(False)

    def do_POST(self):
        self.dispatch(True)

    def read(self, catalog, path):
        if path == "/api/library":
            with self.server.state_lock:
                state = self.server.scan_state.copy()
            with catalog.snapshot():
                root = catalog.root
                library = {"root": str(root) if root else None, "summary": catalog.summary(),
                           "people": catalog.people(), "scan": state}
            self.json(library)
        elif path == "/api/guided":
            self.json(catalog.guided_next())
        elif path == "/api/regroup":
            self.json(catalog.regroup_preview())
        elif path == "/api/photo-reviews":
            self.json({"photos": catalog.photo_reviews()})
        elif match := re.fullmatch(r"/api/photo-reviews/(\d+)", path):
            self.json(catalog.photo_review(int(match[1])))
        elif match := re.fullmatch(r"/api/people/(\d+)", path):
            self.json(catalog.person(int(match[1])))
        elif match := re.fullmatch(r"/api/people/(\d+)/matches", path):
            self.json({"matches": catalog.matches(int(match[1]))})
        elif match := re.fullmatch(r"/api/faces/(\d+)/thumbnail", path):
            self.send_data(catalog.thumbnail(int(match[1])), "image/jpeg")
        elif match := re.fullmatch(r"/api/photos/(\d+)(/thumbnail)?", path):
            photo = catalog.photo_path(int(match[1]))
            self.send_data(preview(photo, 320 if match[2] else 2048), "image/jpeg")
        elif match := re.fullmatch(r"/api/reports/(people|appearances)\.csv", path):
            self.send_data(report_bytes(catalog, match[1]), "text/csv; charset=utf-8",
                           filename=f"{match[1]}.csv")
        else:
            self.json({"error": "Unknown address."}, 404)

    def mutate(self, catalog, path):
        if self.headers.get_content_type() != "application/json":
            self.json({"error": "Expected a JSON request."}, 415)
            return
        length = int(self.headers.get("Content-Length", 0))
        bulk_routes = {"/api/merge-matches", "/api/merge-suggested-faces", "/api/separate-faces",
                       "/api/regroup/apply"}
        max_length = 4 * 1024 * 1024 if path in bulk_routes else 16384
        if not 0 < length <= max_length:
            raise ValueError("Invalid request size.")
        body = json.loads(self.rfile.read(length))
        if not isinstance(body, dict):
            raise ValueError("Expected a JSON object.")

        def identifier(key):
            value = body.get(key)
            if type(value) is not int or value <= 0:
                raise ValueError(f"Expected a positive integer for {key}.")
            return value

        def boolean(key):
            value = body.get(key)
            if type(value) is not bool:
                raise ValueError(f"Expected true or false for {key}.")
            return value

        response = {"ok": True}
        if path == "/api/scan":
            value = body.get("root", "")
            if not isinstance(value, str):
                raise ValueError("Enter a folder path.")
            root = Path(value.strip()).expanduser() if value.strip() else catalog.root
            if root is None or not root.is_dir():
                raise ValueError("Enter an existing photo folder.")
            self.server.start_scan(root)
        elif path == "/api/face-ignored":
            catalog.set_face_ignored(identifier("face_id"), boolean("ignored"))
        elif path == "/api/confirm-face":
            catalog.confirm_face(identifier("face_id"), identifier("person_id"))
        elif path == "/api/photo-checked":
            catalog.set_photo_checked(identifier("photo_id"), boolean("checked"))
        elif path == "/api/tag-photo":
            photo_id = identifier("photo_id")
            person_id = identifier("person_id") if "person_id" in body else None
            name = body.get("name")
            if (person_id is None) == (name is None) or (name is not None and not isinstance(name, str)):
                raise ValueError("Choose an existing person or enter a new name.")
            thumbnail = preview(catalog.photo_path(photo_id), 192)
            response.update(catalog.tag_photo(photo_id, person_id, name, thumbnail))
        elif path == "/api/remove-photo-tag":
            catalog.remove_photo_tag(identifier("face_id"))
        elif path == "/api/regroup/apply":
            token = body.get("token")
            if not isinstance(token, str) or not token:
                raise ValueError("Open a regroup preview before applying changes.")
            response.update(catalog.regroup_apply(token, body.get("excluded_face_ids")))
        elif path == "/api/guided/answer":
            token = body.get("token")
            answer = body.get("answer")
            if not isinstance(token, str) or not token or answer not in ("yes", "no"):
                raise ValueError("Choose Yes or No on the current face.")
            response.update(catalog.guided_decide(
                identifier("face_id"), identifier("person_id"), identifier("source_id"), token, answer,
            ))
        elif path == "/api/guided/undo":
            response.update(catalog.guided_undo(identifier("decision_id")))
        elif path == "/api/rename":
            name = body.get("name")
            if not isinstance(name, str):
                raise ValueError("Enter a name.")
            catalog.rename(identifier("person_id"), name)
        elif path == "/api/merge":
            catalog.merge(identifier("keep_id"), identifier("other_id"))
        elif path == "/api/merge-matches":
            catalog.merge_matches(identifier("keep_id"), body.get("groups"))
        elif path == "/api/merge-suggested-faces":
            catalog.merge_suggested_faces(identifier("keep_id"), body.get("tier"), body.get("groups"))
        elif path == "/api/undo-merge":
            response["person_id"] = catalog.undo_merge()
        elif path == "/api/separate":
            response["person_id"] = catalog.separate(identifier("face_id"))
        elif path == "/api/separate-faces":
            response.update(catalog.separate_faces(identifier("person_id"), body.get("face_ids")))
        elif path == "/api/confirm":
            catalog.confirm(identifier("person_id"))
        else:
            self.json({"error": "Unknown action."}, 404)
            return
        self.json(response)


def serve(database, models, port, launch_browser):
    if not 0 <= port <= 65535:
        raise ValueError("Port must be between 0 and 65535.")
    with ReviewServer(database, models, port) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"Photo Face Organizer is running at {url}  (Ctrl+C to stop)", flush=True)
        if launch_browser:
            webbrowser.open(url)
        server.serve_forever()
