"""Framework-independent, package-owned browser assets and JSON operations.

No templates, styles, forms or scripts are injected into a static client. JSON
requests still enter the application's authorized public operation protocol.
"""

import base64
import binascii
import html
import json
import mimetypes
import re
from pathlib import PurePosixPath
from urllib.parse import parse_qs, unquote, urlparse

HIDDEN_SCHEDULER_FIELDS = frozenset({"at_sec", "created_sec", "expires_sec"})
PUBLIC_TIME_RENAMES = {"due_at": "estimated_completion_at"}
CLIENT_REQUEST_LIMIT = 1024 * 1024
BINARY_CLIENT_REQUEST_LIMIT = 16 * 1024 * 1024


def _declared_binary_size(value, schema, *, field=""):
    """Count only bounded binary strings declared by this public operation.

    The ordinary JSON budget still covers all non-file content, including
    unknown fields. Schema validation and business authorization remain owned
    by the public operation protocol.
    """
    if field == "content_base64" and schema.get("type") == "string":
        limit = schema.get("maxLength")
        if type(limit) is not int or limit <= 0:
            return 0
        if type(value) is not str or len(value) > limit:
            raise ValueError("File content exceeds its declared input limit")
        try:
            base64.b64decode(value, validate=True)
        except (ValueError, binascii.Error) as error:
            raise ValueError("File content must be valid base64") from error
        return len(value)
    if schema.get("type") == "object" and type(value) is dict:
        properties = schema.get("properties", {})
        return sum(
            _declared_binary_size(child, properties[key], field=key)
            for key, child in value.items()
            if key in properties
        )
    if schema.get("type") == "array" and type(value) is list:
        return sum(
            _declared_binary_size(child, schema.get("items", {})) for child in value
        )
    return 0


def _validate_client_request_size(body, length, protocol):
    if length <= CLIENT_REQUEST_LIMIT:
        return
    operation = protocol.operation_schemas().get(body["operation"], {})
    binary_size = _declared_binary_size(
        body["inputs"], operation.get("input_schema", {})
    )
    if not binary_size or length - binary_size > CLIENT_REQUEST_LIMIT:
        raise ValueError("Non-file request content must not exceed 1 MiB")


def project_public_time(value):
    """Map scheduler-only time fields to product-facing completion language."""
    if isinstance(value, list):
        return [project_public_time(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, child in value.items():
        projected = project_public_time(child)
        if key in HIDDEN_SCHEDULER_FIELDS:
            continue
        result[PUBLIC_TIME_RENAMES.get(key, key)] = projected
    if isinstance(result.get("required"), list):
        result["required"] = [
            PUBLIC_TIME_RENAMES.get(key, key)
            for key in result["required"]
            if key not in HIDDEN_SCHEDULER_FIELDS
        ]
    return result


def project_product_config(value):
    """Keep the product inputs needed by the page, not its backend catalogue."""
    projected = project_public_time(value)
    if isinstance(projected, dict) and isinstance(projected.get("operations"), list):
        for operation in projected["operations"]:
            if isinstance(operation, dict):
                operation.pop("output_schema", None)
    return projected


def product_client_identity(package, name, raw):
    """Normalize the HTML title; executable and visual assets belong to the package."""
    if name.endswith((".html", ".htm")):
        text = raw.decode("utf-8")
        title = f"<title>{html.escape(package.display_name)}</title>"
        if re.search(
            r"<title\b[^>]*>.*?</title>", text, flags=re.IGNORECASE | re.DOTALL
        ):
            text = re.sub(
                r"<title\b[^>]*>.*?</title>",
                title,
                text,
                count=1,
                flags=re.IGNORECASE | re.DOTALL,
            )
        elif "</head>" in text:
            text = text.replace("</head>", title + "</head>", 1)
        return text.encode("utf-8")
    return raw


class StaticClientRenderer:
    def __init__(self, world, service, package):
        self.package = package
        self.app_id = package.app_id

    def render(self, page="index", **params):
        return self.package.client_file(self.package.client.entrypoint).read_text(
            encoding="utf-8"
        )

    def action(self, method, form):
        raise ValueError("This client submits its own JSON application requests")


def same_origin_fetch(handler):
    """Recognize the browser's ordinary same-origin fetch context.

    This is a product-surface guard, not an identity system. It prevents the
    documented JSON endpoint from being treated as a public script RPC while a
    browser is loading the selected application. Full GUI-only enforcement
    still belongs at the process/network boundary.
    """
    return handler.headers.get(
        "Sec-Fetch-Site"
    ) == "same-origin" and handler.headers.get("Sec-Fetch-Mode") in {
        "cors",
        "same-origin",
    }


def serve_product_asset(handler, state, path):
    """Route exactly the selected website's declared public files.

    App manifests own asset locations; no directory prefix is implicit. This
    is also the production HTTP decision, rather than an author-only shortcut.
    """
    app_id = handler._host_app(state)
    if app_id is None:
        return False
    package = state.world.apps[app_id]._package_manifest
    if package.client.mode != "static":
        return False
    relative = unquote(path).strip("/")
    if relative not in (*package.client.assets, package.client.entrypoint):
        return False
    if not handler._interface_allows_app(state, app_id, "gui"):
        handler._404()
    else:
        serve_static(handler, state, app_id, relative)
    return True


def serve_static(handler, state, app_id, relative):
    app = state.world.apps[app_id]
    package = app._package_manifest
    relative = unquote(relative).strip("/")
    if "\\" in relative or ".." in PurePosixPath(relative).parts:
        handler._404()
        return
    configuration = getattr(app, "_organization_binding", {}).get("configuration", {})
    if relative.startswith("modules/") and "module_bindings_json" in configuration:
        enabled = configuration.get("enabled_modules")
        if type(enabled) is not list or relative.split("/", 2)[1] not in enabled:
            handler._404()
            return
    if relative in package.client.assets:
        name = relative
    elif relative.startswith("assets/"):
        handler._404()
        return
    elif (
        not relative
        or relative == package.client.entrypoint
        or not PurePosixPath(relative).suffix
    ):
        name = package.client.entrypoint
    else:
        handler._404()
        return
    product_config = PurePosixPath(name).name == "config.json"
    document = name == package.client.entrypoint or name.endswith((".html", ".htm"))
    from lifeworld.gui import site_protection

    # Declared site protection (absent: "none", no change). Documents require
    # the browser session; page data additionally requires it as JSON.
    if document and site_protection.document_gate(handler, state, app_id):
        return
    if product_config and not same_origin_fetch(handler):
        from lifeworld.gui.product_locale import language, public_message

        handler._json(
            public_message(
                {"error": "页面配置需由当前产品页面读取", "code": "context_denied"},
                language(state),
            ),
            403,
        )
        return
    if product_config and site_protection.data_gate(handler, state, app_id):
        return
    raw = package.client_file(name).read_bytes()
    if product_config:
        raw = (
            json.dumps(
                project_product_config(json.loads(raw)),
                ensure_ascii=False,
                separators=(",", ":"),
            )
        ).encode("utf-8")
    if name.endswith((".js", ".mjs")):
        # Existing package-owned shared clients use the public deployment
        # binding to address their selected App. This changes no DOM or style.
        shared = b'"/app-api/call"'
        product = ('"/app-api/' + app_id + '/call"').encode("ascii")
        if shared in raw:
            raw = raw.replace(shared, product)
    raw = product_client_identity(package, name, raw)
    if document:
        raw = site_protection.decorate_document(state, app_id, handler, raw)
    kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
    if name.endswith((".js", ".mjs")):
        kind = "text/javascript"
    handler.send_response(200)
    handler.send_header("Content-Type", kind)
    handler.send_header("X-Content-Type-Options", "nosniff")
    if product_config or name.endswith((".js", ".mjs", ".css", ".html", ".htm")):
        handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler._write_body(raw)


def serve_client_api(handler, state, path, *, post=False, desktop_authorized=False):
    product_host_route = path.startswith("/app-api/")
    if path.startswith("/app-api/"):
        app = handler._host_app(state)
        if app is None:
            handler._404()
            return True
        remainder = path.removeprefix("/app-api/")
        route = remainder.split("/")
        # The Host names the App, so the documented /app-api/<endpoint> and the
        # explicit /app-api/<app_id>/<endpoint> are the same route. Any other
        # app_id, or a deeper path, is not this product's API.
        if len(route) == 1 and route[0]:
            endpoint = route[0]
        elif len(route) == 2 and route[0] == app and route[1]:
            endpoint = route[1]
        else:
            handler._404()
            return True
        path = "/gui/" + app + "/_api/" + endpoint
    parts = path.strip("/").split("/")
    if len(parts) != 4 or parts[0] != "gui" or parts[2] != "_api":
        return False
    if not product_host_route and not desktop_authorized:
        # Product traffic enters through the Host-bound /app-api surface. The
        # renderer's internal /gui path is not a second public API.
        handler._404()
        return True
    app_id, endpoint = parts[1], parts[3]
    if not desktop_authorized and not handler._interface_allows_app(
        state, app_id, "gui"
    ):
        handler._404()
        return True
    protocol = state.svc.renderer_protocol(app_id)
    if endpoint == "operations":
        # Product clients carry the operation data they need. The complete
        # internal catalogue is not a browser-discoverable control surface.
        # An installed desktop client holds an Engine-issued session for this
        # one App and needs the catalogue to start (web_desktop renders the
        # same frontend through its loopback bridge).
        if desktop_authorized and not post:
            handler._json({"app_id": app_id, "operations": protocol.operation_schemas()})
        else:
            handler._404()
        return True
    changes = endpoint == "changes" and not post
    if not changes and (
        not post or endpoint not in {"call", "file-upload", "file-read"}
    ):
        handler._404()
        return True
    if desktop_authorized and not changes:
        return _serve_authorized_client_api(
            handler, state, app_id, endpoint, protocol, post=post
        )
    origin = handler.headers.get("Origin")
    if not desktop_authorized and (
        (not origin and not changes)
        or (
            origin
            and (
                urlparse(origin).scheme not in {"http", "https"}
                or urlparse(origin).netloc.lower()
                != handler.headers.get("Host", "").lower()
            )
        )
        or not same_origin_fetch(handler)
    ):
        handler._json(
            {
                "error": "Request must come from the current product page",
                "code": "context_denied",
            },
            403,
        )
        return True
    from lifeworld.gui import site_protection

    # Installed desktop clients hold their own Engine-issued session.
    if not desktop_authorized and site_protection.api_gate(
        handler, state, app_id, endpoint, post=post
    ):
        return True
    if changes:
        try:
            if handler.headers.get("Content-Length", "0") != "0":
                raise ValueError("Page subscriptions do not accept a body")
            query = urlparse(handler.path).query
            if len(query) > 32768:
                raise ValueError("Page subscription is too large")
            params = parse_qs(query, strict_parsing=True)
            if set(params) != {"views"} or len(params["views"]) != 1:
                raise ValueError("Page subscription requires views")
            app = state.world.apps[app_id]
            before = app._snapshot_runtime()
            stream = state.client_changes.subscribe(
                app_id, json.loads(params["views"][0])
            )
            try:
                if app._snapshot_runtime() != before:
                    state._save()
                handler.defer_product_response(stream)
            except BaseException:
                stream.close()
                raise
        except ValueError as error:
            handler._json({"error": str(error), "code": "invalid_request"}, 400)
        return True
    return _serve_authorized_client_api(
        handler, state, app_id, endpoint, protocol, post=post
    )


def _serve_authorized_client_api(handler, state, app_id, endpoint, protocol, *, post):
    if (
        handler.headers.get("Content-Type", "").split(";", 1)[0].strip()
        != "application/json"
    ):
        handler._json({"error": "JSON required", "code": "invalid_request"}, 415)
        return True
    from lifeworld.gui.client_files import serve_file_api

    if serve_file_api(handler, state, app_id, endpoint, post=post):
        return True
    try:
        length = int(handler.headers.get("Content-Length", "0"))
        if not 0 < length <= BINARY_CLIENT_REQUEST_LIMIT:
            raise ValueError("Request must be between 1 byte and 16 MiB")
        body = json.loads(handler.rfile.read(length))
        if (
            type(body) is not dict
            or set(body) - {"operation", "inputs", "request_id"}
            or not {"operation", "inputs"} <= set(body)
        ):
            raise ValueError("Request requires operation and inputs")
        if (
            type(body["operation"]) is not str
            or type(body["inputs"]) is not dict
            or type(body.get("request_id", "")) is not str
        ):
            raise ValueError("Invalid request types")
        if len(body.get("request_id", "")) > 200:
            raise ValueError("request_id exceeds 200 characters")
        _validate_client_request_size(body, length, protocol)
    except (ValueError, UnicodeError) as error:
        handler._json({"error": str(error), "code": "invalid_request"}, 400)
        return True
    # Business/input failures already carry a public ToolError. Unexpected
    # exceptions must reach the public handler's private incident logger;
    # treating every ValueError as user input exposed implementation details.
    if protocol.is_query(body["operation"]):
        app = state.world.apps[app_id]
        before = app._snapshot_runtime()
        result = protocol.query(body["operation"], body["inputs"])
        # Read-only requests must not manufacture search history or rewrite
        # the entire World. Preserve actual materialized-view/settlement work.
        state._save(skip_clock_only=app._snapshot_runtime() == before)
    else:
        result = protocol.execute(
            body["operation"], body["inputs"], request_id=body.get("request_id", "")
        )
        state._save()
    state._note_call("gui.json:" + app_id + "." + body["operation"])
    handler._json(project_public_time(result))
    return True
