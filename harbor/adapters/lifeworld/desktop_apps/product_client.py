"""Product API client for the signed-in application session."""

import json
import base64
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ProductClient:
    def __init__(self, session):
        self._base_url = session["base_url"]
        self._token = session["token"]

    def request(self, endpoint, body=None):
        if endpoint not in {"operations", "call", "file-upload", "file-read"}:
            raise ValueError("Unsupported product endpoint")
        payload = None if body is None else json.dumps(body).encode()
        if payload is not None and len(payload) > 1024 * 1024:
            raise ValueError("Product request exceeds 1 MiB")
        request = Request(
            self._base_url + "/app-client/" + endpoint,
            data=payload,
            headers={
                "Authorization": "Bearer " + self._token,
                "Content-Type": "application/json",
            },
        )
        try:
            with build_opener(_NoRedirect).open(request, timeout=30) as response:
                return json.loads(response.read(4 * 1024 * 1024))
        except HTTPError as error:
            raise RuntimeError(
                "Product connection refused (HTTP " + str(error.code) + ")"
            ) from None

    def operations(self):
        return self.request("operations")

    def call(self, operation, inputs, request_id=""):
        return self.request(
            "call", {"operation": operation, "inputs": inputs, "request_id": request_id}
        )

    def upload_file(self, name, content, mime="application/octet-stream"):
        return self.request(
            "file-upload",
            {
                "name": name,
                "mime": mime,
                "content_base64": base64.b64encode(content).decode(),
            },
        )

    def read_file(self, document_id):
        result = self.request("file-read", {"document_id": document_id})
        result["content"] = base64.b64decode(
            result.pop("content_base64"), validate=True
        )
        return result
