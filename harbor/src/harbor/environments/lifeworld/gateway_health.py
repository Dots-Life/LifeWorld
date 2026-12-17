from __future__ import annotations

from asyncio import sleep, timeout
import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
import logging
import os
import random
import threading
from time import monotonic
from urllib.parse import urlsplit

import httpx

from harbor.models.trial.outcome import ModelServiceFaultError

logger = logging.getLogger(__name__)
PROBE_TIMEOUT_SEC = float(os.environ.get("LIFEWORLD_GATEWAY_PROBE_TIMEOUT_SEC", "15.0"))
PROBE_ATTEMPTS = int(os.environ.get("LIFEWORLD_GATEWAY_PROBE_ATTEMPTS", "8"))
RETRY_BASE_SEC = float(os.environ.get("LIFEWORLD_GATEWAY_PROBE_BASE_BACKOFF_SEC", "2.0"))
RETRY_MAX_SEC = float(os.environ.get("LIFEWORLD_GATEWAY_PROBE_MAX_BACKOFF_SEC", "30.0"))
RETRY_JITTER_RATIO = 0.25


def _probe_backoff_sec(attempt: int) -> float:
    """Exponential backoff with bounded symmetric jitter (~120–180s over 8 probes)."""
    base = min(RETRY_BASE_SEC * (2 ** (attempt - 1)), RETRY_MAX_SEC)
    if RETRY_JITTER_RATIO <= 0:
        return base
    return max(0.0, base * random.uniform(1.0 - RETRY_JITTER_RATIO, 1.0 + RETRY_JITTER_RATIO))


def _health_url() -> str:
    base_url = os.environ.get("LIFEWORLD_MODEL_BASE_URL", "").rstrip("/")
    try:
        parsed = urlsplit(base_url)
        valid = (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and (parsed.port is None or 0 < parsed.port <= 65535)
            and parsed.username is None
            and parsed.password is None
            and parsed.path in {"", "/v1"}
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        valid = False
    if not valid:
        raise ModelServiceFaultError(
            "LIFEWORLD_MODEL_BASE_URL must identify the current HTTP(S) model gateway",
            code="model_gateway_configuration_invalid",
            retryable=False,
        )
    return base_url.removesuffix("/v1") + "/health/liveliness"


async def probe_model_gateway(health_url: str | None = None) -> None:
    """Run the bounded network probe on its owning, independent event loop."""
    health_url = health_url if health_url is not None else _health_url()
    started = monotonic()
    async with httpx.AsyncClient(
        timeout=PROBE_TIMEOUT_SEC, trust_env=False, follow_redirects=False
    ) as client:
        for attempt in range(1, PROBE_ATTEMPTS + 1):
            cause = None
            try:
                # httpx bounds individual I/O phases. Also bound the whole
                # probe so three attempts plus two backoffs take at most 40 s.
                async with timeout(PROBE_TIMEOUT_SEC):
                    response = await client.get(health_url)
            except (
                TimeoutError,
                httpx.TimeoutException,
                httpx.NetworkError,
                httpx.RemoteProtocolError,
            ) as error:
                cause = error
                reason = type(error).__name__
            except (httpx.HTTPError, httpx.InvalidURL) as error:
                raise ModelServiceFaultError(
                    f"Model gateway probe failed at {health_url}: {type(error).__name__}",
                    code="model_gateway_unavailable",
                    retryable=False,
                ) from error
            else:
                if response.status_code == 200:
                    if attempt > 1:
                        logger.info(
                            "Model gateway health recovered at %s on probe %d/%d after %.2fs",
                            health_url,
                            attempt,
                            PROBE_ATTEMPTS,
                            monotonic() - started,
                        )
                    return
                reason = f"HTTP {response.status_code}"
                if response.status_code not in {408, 429} and not (
                    500 <= response.status_code <= 599
                ):
                    raise ModelServiceFaultError(
                        f"Model gateway unhealthy at {health_url}: {reason}",
                        code="model_gateway_unavailable",
                        retryable=False,
                    )
            elapsed = monotonic() - started
            if attempt == PROBE_ATTEMPTS:
                detail = (
                    f"Model gateway unavailable at {health_url}: {reason}; "
                    f"{attempt} consecutive failed probes over {elapsed:.2f}s"
                )
                logger.error(detail)
                raise ModelServiceFaultError(
                    detail, code="model_gateway_unavailable"
                ) from cause
            delay = _probe_backoff_sec(attempt)
            logger.warning(
                "Model gateway health probe %d/%d failed at %s: %s; "
                "elapsed %.2fs, retrying in %.1fs",
                attempt,
                PROBE_ATTEMPTS,
                health_url,
                reason,
                elapsed,
                delay,
            )
            await sleep(delay)


class GatewayHealthMonitor:
    """Coalesce callers without inheriting the Trial event loop or its DNS pool."""

    def __init__(self, *, freshness_sec: float = 2.0):
        self.executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="model-health"
        )
        self.lock = threading.RLock()
        self.freshness_sec = freshness_sec
        self.probes: dict[str, tuple[Future, float]] = {}

    def check(self, url: str) -> Future:
        with self.lock:
            previous = self.probes.get(url)
            if previous and (
                not previous[0].done() or monotonic() - previous[1] < self.freshness_sec
            ):
                return previous[0]

            def observe():
                started = monotonic()
                asyncio.run(probe_model_gateway(url))
                return monotonic() - started

            future = self.executor.submit(observe)
            self.probes[url] = future, float("inf")

            def completed(done):
                with self.lock:
                    if self.probes.get(url, (None,))[0] is done:
                        self.probes[url] = done, monotonic()

            future.add_done_callback(completed)
            return future


_monitor = GatewayHealthMonitor()


async def require_model_gateway() -> None:
    """Use a recent shared observation; cancellation never cancels other Trials."""
    future = asyncio.wrap_future(_monitor.check(_health_url()))
    # If this caller is cancelled, still retrieve the shared observation's
    # eventual error, without abandoning another Trial's probe.
    future.add_done_callback(
        lambda done: done.exception() if not done.cancelled() else None
    )
    started = monotonic()
    probe_seconds = await asyncio.shield(future)
    observer_seconds = monotonic() - started
    if observer_seconds > probe_seconds + 1:
        logger.warning(
            "Model health observation delayed in controller: observer=%.3fs network=%.3fs",
            observer_seconds,
            probe_seconds,
        )
