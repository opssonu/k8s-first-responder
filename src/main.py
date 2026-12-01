"""Kubernetes Incident First-Responder Operator entrypoint and watch loop."""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from kubernetes import client, config, watch
from kubernetes.client.exceptions import ApiException

from src.collector import DEFAULT_LOG_TAIL_LINES, _iso_or_none, collect_diagnostics
from src.reporter import format_json_report, format_markdown_report
from src.sinks import IncidentSink, build_sinks

logger = logging.getLogger(__name__)

ACTIONABLE_REASONS: frozenset[str] = frozenset(
    {
        "BackOff",
        "OOMKilled",
        "OOMKilling",
        "FailedScheduling",
        "Unhealthy",
        "NodeNotReady",
    }
)
DEFAULT_COOLDOWN_SECONDS = 300
DEFAULT_INCIDENT_DIR = "/tmp/incidents"
DEFAULT_WATCH_TIMEOUT_SECONDS = 60
DEFAULT_HEALTH_PORT = 8080


class TTLCache:
    """In-memory TTL deduplication cache keyed by (namespace, pod_name, reason)."""

    def __init__(
        self,
        ttl_seconds: int = DEFAULT_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds < 0:
            raise ValueError("ttl_seconds must be non-negative")
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._entries: dict[tuple[str, str, str], float] = {}

    def _evict_expired(self, now: float) -> None:
        expired = [k for k, expires_at in self._entries.items() if expires_at <= now]
        for key in expired:
            del self._entries[key]

    def should_process(self, key: tuple[str, str, str]) -> bool:
        """Return True and record the key if not currently within its cooldown TTL."""
        now = self._clock()
        self._evict_expired(now)

        expires_at = self._entries.get(key)
        if expires_at is not None and expires_at > now:
            return False

        self._entries[key] = now + self.ttl_seconds
        return True

    def __len__(self) -> int:
        self._evict_expired(self._clock())
        return len(self._entries)


def load_kube_client() -> client.CoreV1Api:
    """Load in-cluster Kubernetes config first, falling back to local kubeconfig."""
    try:
        config.load_incluster_config()
        logger.info("Loaded in-cluster Kubernetes configuration.")
    except config.ConfigException:
        config.load_kube_config()
        logger.info("Loaded local kubeconfig configuration.")
    return client.CoreV1Api()


def parse_watched_namespaces(raw: str | None) -> set[str]:
    """Parse a comma-separated WATCH_NAMESPACES env var into a set."""
    if not raw:
        return set()
    return {ns.strip() for ns in raw.split(",") if ns.strip()}


def _env_int(name: str, default: int) -> int:
    """Parse an integer environment variable, falling back to default when unset or blank."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def extract_actionable_event(
    event: Any,
    watched_namespaces: set[str] | None = None,
) -> dict[str, Any] | None:
    """Filter a Kubernetes Event object and return normalized metadata if actionable."""
    if getattr(event, "type", None) != "Warning":
        return None

    reason = getattr(event, "reason", None)
    if reason not in ACTIONABLE_REASONS:
        return None

    involved = getattr(event, "involved_object", None)
    if involved is None:
        return None

    kind = getattr(involved, "kind", None) or "Unknown"
    name = getattr(involved, "name", None) or "unknown"
    namespace = (
        getattr(involved, "namespace", None)
        or getattr(getattr(event, "metadata", None), "namespace", None)
        or ""
    )

    if watched_namespaces and kind != "Node" and namespace not in watched_namespaces:
        return None

    return {
        "type": event.type,
        "reason": reason,
        "kind": kind,
        "name": name,
        "namespace": namespace,
        "message": getattr(event, "message", None) or "",
        "count": getattr(event, "count", None) or 1,
        "first_timestamp": _iso_or_none(
            getattr(event, "first_timestamp", None) or getattr(event, "event_time", None)
        ),
        "last_timestamp": _iso_or_none(
            getattr(event, "last_timestamp", None) or getattr(event, "event_time", None)
        ),
    }


class FirstResponderOperator:
    """Watches cluster Warning events, collects triage bundles, and writes reports."""

    def __init__(
        self,
        v1: client.CoreV1Api,
        sinks: Sequence[IncidentSink],
        dedup_cache: TTLCache | None = None,
        watched_namespaces: set[str] | None = None,
        tail_lines: int = DEFAULT_LOG_TAIL_LINES,
        watch_timeout_seconds: int = DEFAULT_WATCH_TIMEOUT_SECONDS,
    ) -> None:
        self.v1 = v1
        self.sinks = list(sinks)
        self.dedup_cache = dedup_cache or TTLCache()
        self.watched_namespaces = watched_namespaces or set()
        self.tail_lines = tail_lines
        self.watch_timeout_seconds = watch_timeout_seconds
        self._shutdown = threading.Event()
        self._ready = threading.Event()
        self._active_watch: watch.Watch | None = None

    @property
    def is_alive(self) -> bool:
        """Return True while the operator has not been asked to shut down."""
        return not self._shutdown.is_set()

    @property
    def is_ready(self) -> bool:
        """Return True once the watch loop is active and not shutting down."""
        return self._ready.is_set() and not self._shutdown.is_set()

    def request_shutdown(self, signum: int | None = None, _frame: Any = None) -> None:
        """Signal the watch loop to stop cleanly."""
        if signum is not None:
            try:
                sig_name = signal.Signals(signum).name
            except ValueError:
                sig_name = str(signum)
            logger.info("Received %s; shutting down cleanly...", sig_name)
        else:
            logger.info("Shutdown requested; stopping watch loop...")

        self._ready.clear()
        self._shutdown.set()
        active = self._active_watch
        if active is not None:
            active.stop()

    def handle_event(self, event: Any) -> dict[str, Any] | None:
        """Process a single Kubernetes event through filter -> dedup -> collect -> report -> sink."""
        event_info = extract_actionable_event(event, self.watched_namespaces)
        if event_info is None:
            return None

        dedup_key = (
            event_info["namespace"] or "cluster",
            event_info["name"],
            event_info["reason"],
        )
        if not self.dedup_cache.should_process(dedup_key):
            logger.debug("Skipping deduplicated event %s", dedup_key)
            return None

        logger.info(
            "Triggered on Warning event: %s %s/%s (%s)",
            event_info["reason"],
            event_info["namespace"] or "cluster",
            event_info["name"],
            event_info["kind"],
        )

        bundle = collect_diagnostics(self.v1, event_info, tail_lines=self.tail_lines)
        json_report = format_json_report(bundle)
        markdown_report = format_markdown_report(bundle)

        for sink in self.sinks:
            try:
                sink.write(bundle, json_report, markdown_report)
            except Exception:
                logger.exception("Sink %s failed for incident %s", type(sink).__name__, bundle["incident_id"])

        return bundle

    def _seed_resource_version(self) -> str | None:
        """Fetch the current list resourceVersion so startup does not replay historical events."""
        try:
            initial = self.v1.list_event_for_all_namespaces(limit=1)
            rv = initial.metadata.resource_version if initial.metadata else None
            logger.info("Starting event watch from resourceVersion=%s", rv)
            return rv
        except ApiException as exc:
            logger.warning(
                "Could not seed initial resourceVersion (HTTP %s %s); watching from latest.",
                exc.status,
                exc.reason,
            )
            return None

    def run(self) -> None:
        """Run the Kubernetes Event watch loop until shutdown is requested."""
        resource_version = self._seed_resource_version()
        self._ready.set()

        while not self._shutdown.is_set():
            watcher = watch.Watch()
            self._active_watch = watcher
            try:
                stream_kwargs: dict[str, Any] = {
                    "timeout_seconds": self.watch_timeout_seconds,
                }
                if resource_version:
                    stream_kwargs["resource_version"] = resource_version

                for raw_event in watcher.stream(
                    self.v1.list_event_for_all_namespaces,
                    **stream_kwargs,
                ):
                    if self._shutdown.is_set():
                        break

                    event_obj = raw_event.get("object")
                    if event_obj is None:
                        continue

                    metadata = getattr(event_obj, "metadata", None)
                    if metadata and getattr(metadata, "resource_version", None):
                        resource_version = metadata.resource_version

                    if raw_event.get("type") in ("ADDED", "MODIFIED"):
                        self.handle_event(event_obj)
            except ApiException as exc:
                if exc.status == 410:
                    logger.info("Watch resourceVersion expired (410 Gone); re-syncing.")
                    resource_version = self._seed_resource_version()
                elif not self._shutdown.is_set():
                    logger.warning("Kubernetes API error in watch loop: HTTP %s %s", exc.status, exc.reason)
                    self._shutdown.wait(timeout=5)
            except Exception:
                if not self._shutdown.is_set():
                    logger.exception("Unexpected error in watch loop; retrying in 5s.")
                    self._shutdown.wait(timeout=5)
            finally:
                watcher.stop()
                self._active_watch = None

        self._ready.clear()
        logger.info("First-Responder Operator stopped.")


class HealthServer:
    """Lightweight HTTP probe server exposing /healthz and /readyz."""

    def __init__(
        self,
        operator: FirstResponderOperator,
        host: str = "0.0.0.0",
        port: int = DEFAULT_HEALTH_PORT,
    ) -> None:
        self._operator = operator

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/healthz":
                    status = 200 if operator.is_alive else 503
                    body = b"ok\n" if status == 200 else b"shutting down\n"
                elif self.path == "/readyz":
                    status = 200 if operator.is_ready else 503
                    body = b"ready\n" if status == 200 else b"not ready\n"
                else:
                    status = 404
                    body = b"not found\n"

                self.send_response(status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer((host, port), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="health-probe-server",
            daemon=True,
        )

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    def start(self) -> None:
        self._thread.start()
        logger.info("Health probe server listening on :%s (/healthz, /readyz)", self.port)

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def configure_logging() -> None:
    """Configure structured, readable logging for the operator."""
    level_name = os.getenv("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=sys.stdout,
    )


def main() -> int:
    """Initialize configuration, register signal handlers, and start the operator."""
    configure_logging()

    watched_namespaces = parse_watched_namespaces(os.getenv("WATCH_NAMESPACES"))
    cooldown_seconds = _env_int("COOLDOWN_SECONDS", DEFAULT_COOLDOWN_SECONDS)
    incident_dir = os.getenv("INCIDENT_DIR", DEFAULT_INCIDENT_DIR).strip() or DEFAULT_INCIDENT_DIR
    s3_bucket = os.getenv("S3_BUCKET", "").strip()
    s3_prefix = os.getenv("S3_PREFIX", "incidents").strip() or "incidents"
    tail_lines = _env_int("LOG_TAIL_LINES", DEFAULT_LOG_TAIL_LINES)
    health_port = _env_int("HEALTH_PORT", DEFAULT_HEALTH_PORT)

    logger.info(
        "Starting First-Responder Operator (namespaces=%s, cooldown=%ss, incident_dir=%s, s3_bucket=%s, health_port=%s)",
        sorted(watched_namespaces) if watched_namespaces else "ALL",
        cooldown_seconds,
        incident_dir,
        s3_bucket or "disabled",
        health_port,
    )

    v1 = load_kube_client()
    sinks: list[IncidentSink] = build_sinks(
        incident_dir=incident_dir,
        s3_bucket=s3_bucket,
        s3_prefix=s3_prefix,
    )
    dedup_cache = TTLCache(ttl_seconds=cooldown_seconds)

    operator = FirstResponderOperator(
        v1=v1,
        sinks=sinks,
        dedup_cache=dedup_cache,
        watched_namespaces=watched_namespaces,
        tail_lines=tail_lines,
    )

    signal.signal(signal.SIGINT, operator.request_shutdown)
    signal.signal(signal.SIGTERM, operator.request_shutdown)

    health_server = HealthServer(operator, port=health_port) if health_port > 0 else None
    if health_server is not None:
        health_server.start()

    try:
        operator.run()
    finally:
        if health_server is not None:
            health_server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
