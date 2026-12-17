"""Loopback-only author GUI preview; no privileged or evaluation HTTP API."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
import mimetypes

from ..gui.declarative_renderer import DeclarativePackageRenderer
from .fixture import build_fixture


def preview_server(fixture, port=8910):
    world, service = build_fixture(fixture)
    renderers = {
        name: DeclarativePackageRenderer(world, service, app._package_manifest)
        for name, app in world.apps.items()
    }

    class Handler(BaseHTTPRequestHandler):
        def respond(self, status, body, content_type="text/html; charset=utf-8"):
            body = body.encode() if isinstance(body, str) else body
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            try:
                parsed = urlparse(self.path)
                parts = parsed.path.strip("/").split("/")
                if parts == [""]:
                    import html

                    self.respond(
                        200,
                        '<!doctype html><html lang="zh"><meta charset="utf-8"><title>内容预览</title><h1>内容预览</h1>'
                        + "".join(
                            f'<p><a href="/gui/{name}/">{html.escape(renderer.package.display_name)}</a></p>'
                            for name, renderer in renderers.items()
                        ),
                    )
                    return
                if len(parts) >= 5 and parts[:3] == ["gui", "assets", "apps"]:
                    app_id, asset = parts[3], "/".join(parts[4:])
                    package = renderers[app_id].package
                    if asset not in package.client.assets:
                        raise KeyError(asset)
                    self.respond(
                        200,
                        package.client_file(asset).read_bytes(),
                        mimetypes.guess_type(asset)[0] or "application/octet-stream",
                    )
                    return
                if parts[0] != "gui" or len(parts) not in {2, 3}:
                    raise KeyError(parsed.path)
                renderer = renderers[parts[1]]
                page = parts[2] if len(parts) == 3 else "index"
                params = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
                self.respond(200, renderer.render(page, **params))
            except KeyError:
                self.respond(404, "页面不存在")
            except Exception as exc:
                import html

                self.respond(
                    422, "<h1>作者预览错误</h1><pre>" + html.escape(str(exc)) + "</pre>"
                )

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 0 or length > 1024 * 1024:
                    raise ValueError("form exceeds 1 MiB")
                parts = urlparse(self.path).path.strip("/").split("/")
                if len(parts) != 3 or parts[0] != "gui":
                    raise KeyError(self.path)
                form = {
                    k: v[-1]
                    for k, v in parse_qs(
                        self.rfile.read(length).decode(), keep_blank_values=True
                    ).items()
                }
                result = renderers[parts[1]].action(parts[2], form)
                self.send_response(303)
                self.send_header("Location", result.redirect or f"/gui/{parts[1]}/")
                self.end_headers()
            except Exception as exc:
                import html

                self.respond(422, html.escape(str(exc)))

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    return server
