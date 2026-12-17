#!/usr/bin/python3
"""Launch installed desktop applications with the current user account."""

import argparse
import contextlib
import fcntl
import traceback
import json
import mimetypes
import os
from pathlib import Path
import platform
import runpy
import secrets
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from urllib.request import build_opener, ProxyHandler

from product_client import ProductClient


def probe(adapter):
    if (
        platform.system() != "Linux"
        or platform.machine() != "x86_64"
        or sys.version_info[:2] != (3, 10)
    ):
        raise RuntimeError("Client requires Linux x86_64 with Python 3.10")
    if adapter == "python-tk":
        import tkinter

        if tkinter.TkVersion != 8.6:
            raise RuntimeError("Client requires Tk 8.6")
    elif adapter == "gtk-webkit":
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("WebKit2", "4.1")
        from gi.repository import Gtk, WebKit2  # noqa: F401
    else:
        raise ValueError("Unsupported desktop adapter")


def probe_loopback(port):
    """Exercise both directions through the sealed guest firewall before launch."""
    if type(port) is not int or not 19000 <= port < 20000:
        raise ValueError("Invalid desktop client loopback port")
    path = "/" + secrets.token_urlsafe(24)

    class Probe(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(204 if self.path == path else 404)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", port), Probe)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with build_opener(ProxyHandler({})).open(
            f"http://127.0.0.1:{port}{path}", timeout=5
        ) as response:
            if response.status != 204:
                raise RuntimeError("Desktop client loopback probe failed")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def start_web(config, product):
    from gi.repository import Gtk, WebKit2

    port = config["bridge_port"]
    if type(port) is not int or not 19000 <= port < 20000:
        raise ValueError("Invalid desktop client loopback port")
    root = Path(config["payload"])
    allowed = set(config["files"])
    nonce = secrets.token_urlsafe(24)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, status, raw, kind="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'",
            )
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            path = urlsplit(self.path).path
            if self.headers.get("Host") != host or not path.startswith(
                "/" + nonce + "/"
            ):
                self.send(404, b"")
                return
            name = path.removeprefix("/" + nonce + "/") or config["entrypoint"]
            if name == "app-api/operations":
                try:
                    self.send(200, json.dumps(product.operations()).encode())
                except Exception:
                    self.send(502, b'{"error":"Unable to connect to product"}')
            elif name in allowed:
                kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
                if name.endswith((".js", ".mjs")):
                    kind = "text/javascript"
                self.send(200, (root / name).read_bytes(), kind)
            else:
                self.send(404, b"")

        def do_POST(self):
            if (
                self.headers.get("Host") != host
                or self.path
                not in {
                    "/" + nonce + "/app-api/" + name
                    for name in ("call", "file-upload", "file-read")
                }
                or self.headers.get("Origin") != origin
                or self.headers.get("Sec-Fetch-Site") == "cross-site"
            ):
                self.send(403, b'{"error":"Request refused"}')
                return
            try:
                if (
                    self.headers.get("Content-Type", "").split(";", 1)[0]
                    != "application/json"
                ):
                    raise ValueError("JSON required")
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 1024 * 1024:
                    raise ValueError("Invalid request length")
                body = json.loads(self.rfile.read(size))
                result = product.request(self.path.rsplit("/", 1)[-1], body)
                self.send(200, json.dumps(result).encode())
            except Exception:
                self.send(502, b'{"error":"Unable to complete product request"}')

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    host = "127.0.0.1:" + str(server.server_port)
    origin = "http://" + host
    threading.Thread(target=server.serve_forever, daemon=True).start()
    window = Gtk.Window(title=config["name"])
    window.set_wmclass(config["app_id"], config["app_id"])
    window.set_default_size(1000, 720)
    window.set_icon_from_file(str(root / "icon.svg"))
    context = WebKit2.WebContext.new_ephemeral()
    web = WebKit2.WebView.new_with_context(context)
    web.get_settings().set_enable_developer_extras(False)
    web.get_settings().set_allow_file_access_from_file_urls(False)
    web.get_settings().set_allow_universal_access_from_file_urls(False)

    def navigation(view, decision, kind):
        if kind == WebKit2.PolicyDecisionType.NAVIGATION_ACTION:
            uri = decision.get_navigation_action().get_request().get_uri()
            if uri.startswith("blob:" + origin + "/"):
                decision.download()
                return True
            if not uri.startswith(origin + "/" + nonce + "/"):
                decision.ignore()
                return True
        if kind == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION:
            decision.ignore()
            return True
        return False

    def download_started(context, download):
        def destination(download, suggested):
            dialog = Gtk.FileChooserDialog(
                title="Save file", parent=window, action=Gtk.FileChooserAction.SAVE
            )
            dialog.add_buttons(
                "Cancel", Gtk.ResponseType.CANCEL, "Save", Gtk.ResponseType.ACCEPT
            )
            dialog.set_do_overwrite_confirmation(True)
            dialog.set_current_name(Path(suggested).name)
            if dialog.run() == Gtk.ResponseType.ACCEPT:
                download.set_destination(Path(dialog.get_filename()).as_uri())
            else:
                download.cancel()
            dialog.destroy()
            return True

        download.connect("decide-destination", destination)

    context.connect("download-started", download_started)
    web.connect("decide-policy", navigation)
    web.connect("permission-request", lambda view, request: (request.deny(), True)[1])
    window.connect("destroy", lambda *args: Gtk.main_quit())
    window.add(web)
    web.load_uri(origin + "/" + nonce + "/" + config["entrypoint"])
    window.show_all()
    try:
        Gtk.main()
    finally:
        server.shutdown()
        server.server_close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe", choices=["gtk-webkit", "python-tk"])
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("configuration", nargs="?")
    args = parser.parse_args()
    if args.probe:
        probe(args.probe)
        print("ready")
        return
    config = json.loads(Path(args.configuration).read_text())
    probe(config["adapter"])
    product = ProductClient(config["session"])
    if args.check:
        if config["adapter"] == "gtk-webkit":
            probe_loopback(config["bridge_port"])
        product.operations()
        print("ready")
        return
    # One process per installation. A crashed process releases the OS lock;
    # reopening reconnects to the existing application session.
    data = Path(config["user_data"])
    with (data / "application.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if args.status:
                print("running")
            return
        if args.status:
            print("stopped")
            return
        os.chdir(data)
        with (
            (data / "application.log").open("w") as log,
            contextlib.redirect_stdout(log),
            contextlib.redirect_stderr(log),
        ):
            try:
                if config["adapter"] == "gtk-webkit":
                    start_web(config, product)
                else:
                    sys.path.insert(0, config["payload"])
                    runpy.run_path(
                        str(Path(config["payload"]) / config["entrypoint"]),
                        run_name="__main__",
                        init_globals={
                            "product": product,
                            "product_name": config["name"],
                        },
                    )
            except Exception:
                traceback.print_exc()
                raise SystemExit("Application could not start; see its application.log")


if __name__ == "__main__":
    main()
