"""Retry transient inference transport failures before any world execution."""

import http.client
import time
import urllib.error
import urllib.request

MAX_TRANSPORT_ATTEMPTS = 3
TRANSIENT_HTTP = {408, 429, 500, 502, 503, 504}


def read_response(request, timeout, attempts):
    deadline = time.monotonic() + timeout
    for index in range(MAX_TRANSPORT_ATTEMPTS):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("model transport exhausted its total deadline")
        started = time.monotonic()
        row = {
            "attempt": len(attempts) + 1,
            "elapsed_sec": 0.0,
            "status": None,
            "request_id": "",
            "error": "",
        }
        attempts.append(row)
        try:
            with urllib.request.urlopen(request, timeout=min(180, remaining)) as response:
                headers = getattr(response, "headers", {})
                row["request_id"] = headers.get(
                    "x-request-id", headers.get("request-id", "")
                )
                row["status"] = getattr(response, "status", 200)
                return response.read()
        except urllib.error.HTTPError as error:
            row["status"] = error.code
            row["request_id"] = (error.headers or {}).get("x-request-id", "")
            row["error"] = f"HTTP {error.code}"
            error.close()
            if error.code not in TRANSIENT_HTTP or index + 1 == MAX_TRANSPORT_ATTEMPTS:
                raise
        except (OSError, http.client.HTTPException) as error:
            row["error"] = type(error).__name__
            if index + 1 == MAX_TRANSPORT_ATTEMPTS:
                raise
        finally:
            row["elapsed_sec"] = round(time.monotonic() - started, 6)
        time.sleep(min(index + 1, max(0, deadline - time.monotonic())))
