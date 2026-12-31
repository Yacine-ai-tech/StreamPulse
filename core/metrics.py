"""Prometheus metrics for the HTTP API."""
import time

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

REQUESTS = Counter("streampulse_http_requests_total", "HTTP requests", ["method", "path", "status"])
LATENCY = Histogram("streampulse_http_request_duration_seconds", "HTTP request duration", ["path"])


class MetricsMiddleware:
    """Pure ASGI middleware, so streaming responses are not buffered."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = time.perf_counter()
        status = {"code": 500}

        async def record(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, record)
        finally:
            # The route template, never the raw URL: ids in paths would create
            # an unbounded number of series.
            path = getattr(scope.get("route"), "path", "unmatched")
            REQUESTS.labels(scope["method"], path, status["code"]).inc()
            LATENCY.labels(path).observe(time.perf_counter() - started)


def render():
    return generate_latest(), CONTENT_TYPE_LATEST
