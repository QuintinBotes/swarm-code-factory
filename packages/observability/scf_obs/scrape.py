"""The service's Prometheus scrape endpoint: ``/metrics`` on a port of its own (#661).

It asks for no credentials, so it never shares the port a service answers the public
on: no edge proxy routes to this one and no compose file publishes it.
"""

from __future__ import annotations

import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from scf_obs.metrics import RecordingMetrics, get_metrics, render_prometheus

__all__ = ["METRICS_PATH", "start_scrape_server"]

METRICS_PATH = "/metrics"

_log = logging.getLogger(__name__)


class _ScrapeHandler(BaseHTTPRequestHandler):
    timeout = 10  # seconds a silent client may hold a thread

    def do_GET(self) -> None:
        if self.path != METRICS_PATH:
            self.send_error(404)
            return
        metrics = get_metrics()
        body = (
            render_prometheus(metrics) if isinstance(metrics, RecordingMetrics) else ""
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """No access log: one line per scrape, every 15 seconds."""


def start_scrape_server(port: int) -> ThreadingHTTPServer | None:
    """Serve this process's metrics on ``port``, or ``None`` when the port is taken.

    The registry is per process, so only one process of a container can be scraped.
    """
    try:
        # Every interface of the container, as the compose network reaches it.
        server = ThreadingHTTPServer(("0.0.0.0", port), _ScrapeHandler)  # nosec B104  # unpublished
    except OSError:
        _log.warning("port %d is taken: this process serves no %s", port, METRICS_PATH)
        return None
    threading.Thread(target=server.serve_forever, name="scf-metrics", daemon=True).start()
    return server
