"""Verify every declared website through the guest's ordinary TLS stack."""

import json
import sys
from urllib.request import ProxyHandler, build_opener


def check(urls):
    client = build_opener(ProxyHandler({}))
    for url in urls:
        with client.open(url, timeout=30) as response:
            if response.status != 200 or not response.url.startswith("https://"):
                raise RuntimeError("product HTTPS readiness failed: " + url)
            if "text/html" not in response.headers.get("Content-Type", ""):
                raise RuntimeError("product did not return its website: " + url)
            body = response.read(2 * 1024 * 1024)
            if b"<title" not in body.lower():
                raise RuntimeError("product returned no HTML title: " + url)
        print(json.dumps({"url": url, "https": True, "status": 200}), flush=True)


if __name__ == "__main__":
    check(json.loads(sys.argv[1]))
