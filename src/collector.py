"""Diagnostic bundle collector for Kubernetes Warning events."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from kubernetes import client
from kubernetes.client.exceptions import ApiException

logger = logging.getLogger(__name__)

DEFAULT_LOG_TAIL_LINES = 100
TRACKED_NODE_CONDITIONS = ("MemoryPressure", "DiskPressure", "PIDPressure", "Ready")


def _iso_or_none(value: Any) -> str | None:
    """Convert datetime-like Kubernetes timestamps to ISO-8601 strings."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc).isoformat()
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def _extract_state(state: Any) -> dict[str, Any]:
    """Serialize a V1ContainerState object into a plain dictionary."""
    if state is None:
        return {"status": "unknown"}

    if getattr(state, "running", None) is not None:
        return {
            "status": "running",
            "started_at": _iso_or_none(state.running.started_at),
        }

    if getattr(state, "waiting", None) is not None:
        return {
            "status": "waiting",
            "reason": state.waiting.reason,
            "message": state.waiting.message,
        }

    if getattr(state, "terminated", None) is not None:
        return {
            "status": "terminated",
            "exit_code": state.terminated.exit_code,
            "signal": state.terminated.signal,
            "reason": state.terminated.reason,
            "message": state.terminated.message,
            "started_at": _iso_or_none(state.terminated.started_at),
            "finished_at": _iso_or_none(state.terminated.finished_at),
        }

    return {"status": "unknown"}


def _extract_container_status(status: Any) -> dict[str, Any]:
    """Extract key diagnostic fields from a V1ContainerStatus object."""
    return {
        "name": status.name,
        "image": status.image,
        "ready": bool(status.ready),
        "restart_count": int(status.restart_count or 0),
        "state": _extract_state(status.state),
        "last_state": _extract_state(status.last_state),
    }


def fetch_container_logs(
    v1: client.CoreV1Api,
    namespace: str,
    pod_name: str,
    container_name: str,
    tail_lines: int = DEFAULT_LOG_TAIL_LINES,
    previous: bool = False,
) -> str:
    """Fetch current or previous container logs, handling 400/404 gracefully."""
    try:
        logs = v1.read_namespaced_pod_log(
            name=pod_name,
            namespace=namespace,
            container=container_name,
            tail_lines=tail_lines,
            previous=previous,
        )
        return logs if logs else "(empty logs)"
    except ApiException as exc:
        if previous and exc.status in (400, 404):
            return "(no previous container logs available)"
        if exc.status in (400, 404):
            return f"(logs unavailable: HTTP {exc.status})"
        logger.warning(
            "Failed to fetch %s logs for %s/%s container %s: HTTP %s %s",
            "previous" if previous else "current",
            namespace,
            pod_name,
            container_name,
            exc.status,
            exc.reason,
        )
        return f"(error fetching logs: HTTP {exc.status} {exc.reason})"


def collect_pod_events(
    v1: client.CoreV1Api,
    namespace: str,
    pod_name: str,
) -> list[dict[str, Any]]:
    """Collect events scoped to a specific pod."""
    try:
        event_list = v1.list_namespaced_event(
            namespace=namespace,
            field_selector=f"involvedObject.name={pod_name},involvedObject.kind=Pod",
        )
    except ApiException as exc:
        logger.warning(
            "Failed to list events for %s/%s: HTTP %s %s",
            namespace,
            pod_name,
            exc.status,
            exc.reason,
        )
        return []

    events: list[dict[str, Any]] = []
    for item in event_list.items or []:
        source_component = None
        if getattr(item, "source", None) is not None:
            source_component = item.source.component
        events.append(
            {
                "type": item.type,
                "reason": item.reason,
                "message": item.message,
                "count": item.count or 1,
                "source": source_component,
                "first_timestamp": _iso_or_none(item.first_timestamp or item.event_time),
                "last_timestamp": _iso_or_none(item.last_timestamp or item.event_time),
            }
        )

    events.sort(key=lambda e: e.get("last_timestamp") or "")
    return events


def collect_node_conditions(
    v1: client.CoreV1Api,
    node_name: str,
) -> dict[str, Any]:
    """Collect host node pressure and readiness conditions."""
    try:
        node = v1.read_node(name=node_name)
    except ApiException as exc:
        logger.warning(
            "Failed to read node %s: HTTP %s %s",
            node_name,
            exc.status,
            exc.reason,
        )
        return {
            "name": node_name,
            "error": f"HTTP {exc.status} {exc.reason}",
            "conditions": {},
        }

    conditions: dict[str, dict[str, Any]] = {}
    for cond in (node.status.conditions if node.status and node.status.conditions else []):
        if cond.type in TRACKED_NODE_CONDITIONS:
            conditions[cond.type] = {
                "status": cond.status,
                "reason": cond.reason,
                "message": cond.message,
                "last_transition_time": _iso_or_none(cond.last_transition_time),
            }

    return {
        "name": node_name,
        "unschedulable": bool(node.spec.unschedulable) if node.spec else False,
        "conditions": conditions,
    }


def _build_incident_id(
    collected_at: datetime,
    namespace: str,
    target_name: str,
    reason: str,
) -> str:
    """Create a deterministic, filesystem-safe incident identifier."""
    ts = collected_at.strftime("%Y%m%dT%H%M%SZ")
    ns = namespace or "cluster"
    return f"{ts}_{ns}_{target_name}_{reason}"


def collect_diagnostics(
    v1: client.CoreV1Api,
    event_info: dict[str, Any],
    tail_lines: int = DEFAULT_LOG_TAIL_LINES,
) -> dict[str, Any]:
    """Collect a full diagnostic triage bundle for an actionable Warning event."""
    collected_at = datetime.now(timezone.utc)
    raw_namespace = event_info.get("namespace") or ""
    target_name = event_info.get("name") or "unknown"
    target_kind = event_info.get("kind") or "Pod"
    namespace = raw_namespace if target_kind == "Node" else (raw_namespace or "default")
    reason = event_info.get("reason") or "Unknown"

    incident_id = _build_incident_id(collected_at, namespace, target_name, reason)

    bundle: dict[str, Any] = {
        "incident_id": incident_id,
        "collected_at": collected_at.isoformat(),
        "event": event_info,
        "pod": None,
        "logs": {},
        "pod_events": [],
        "node": None,
    }

    node_name: str | None = None

    if target_kind == "Pod":
        try:
            pod = v1.read_namespaced_pod(name=target_name, namespace=namespace)
            node_name = pod.spec.node_name if pod.spec else None

            container_statuses = [
                _extract_container_status(cs)
                for cs in (pod.status.container_statuses or [])
            ] if pod.status else []

            init_container_statuses = [
                _extract_container_status(cs)
                for cs in (pod.status.init_container_statuses or [])
            ] if pod.status else []

            pod_conditions = [
                {
                    "type": c.type,
                    "status": c.status,
                    "reason": c.reason,
                    "message": c.message,
                }
                for c in (pod.status.conditions or [])
            ] if pod.status else []

            bundle["pod"] = {
                "name": target_name,
                "namespace": namespace,
                "phase": pod.status.phase if pod.status else None,
                "pod_ip": pod.status.pod_ip if pod.status else None,
                "host_ip": pod.status.host_ip if pod.status else None,
                "node_name": node_name,
                "start_time": _iso_or_none(pod.status.start_time if pod.status else None),
                "conditions": pod_conditions,
                "init_containers": init_container_statuses,
                "containers": container_statuses,
            }

            container_names: list[str] = []
            seen_containers: set[str] = set()

            def _add_container_name(cname: str | None) -> None:
                if cname and cname not in seen_containers:
                    seen_containers.add(cname)
                    container_names.append(cname)

            spec_init = getattr(pod.spec, "init_containers", None) if pod.spec else None
            if spec_init:
                for c in spec_init:
                    _add_container_name(c.name)
            else:
                for cs in init_container_statuses:
                    _add_container_name(cs["name"])

            spec_containers = getattr(pod.spec, "containers", None) if pod.spec else None
            if spec_containers:
                for c in spec_containers:
                    _add_container_name(c.name)
            else:
                for cs in container_statuses:
                    _add_container_name(cs["name"])

            for container_name in container_names:
                bundle["logs"][container_name] = {
                    "current": fetch_container_logs(
                        v1=v1,
                        namespace=namespace,
                        pod_name=target_name,
                        container_name=container_name,
                        tail_lines=tail_lines,
                        previous=False,
                    ),
                    "previous": fetch_container_logs(
                        v1=v1,
                        namespace=namespace,
                        pod_name=target_name,
                        container_name=container_name,
                        tail_lines=tail_lines,
                        previous=True,
                    ),
                }
        except ApiException as exc:
            logger.warning(
                "Failed to read pod %s/%s: HTTP %s %s",
                namespace,
                target_name,
                exc.status,
                exc.reason,
            )
            bundle["pod"] = {
                "name": target_name,
                "namespace": namespace,
                "error": f"HTTP {exc.status} {exc.reason}",
            }

        bundle["pod_events"] = collect_pod_events(v1, namespace, target_name)

    elif target_kind == "Node":
        node_name = target_name

    if node_name:
        bundle["node"] = collect_node_conditions(v1, node_name)

    return bundle
