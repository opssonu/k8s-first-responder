"""Structured JSON and Markdown incident report formatters."""

from __future__ import annotations

import json
from typing import Any


def format_json_report(bundle: dict[str, Any]) -> str:
    """Serialize the diagnostic bundle to formatted JSON."""
    return json.dumps(bundle, indent=2, default=str)


def _format_state_summary(state: dict[str, Any]) -> str:
    """Render a compact one-line summary of a container state dict."""
    status = state.get("status", "unknown")
    if status == "terminated":
        reason = state.get("reason") or "Terminated"
        exit_code = state.get("exit_code")
        return f"terminated ({reason}, exit={exit_code})"
    if status == "waiting":
        reason = state.get("reason") or "Waiting"
        return f"waiting ({reason})"
    if status == "running":
        return "running"
    return "unknown"


def format_markdown_report(bundle: dict[str, Any]) -> str:
    """Render a human-readable Markdown incident triage report."""
    incident_id = bundle.get("incident_id", "unknown")
    collected_at = bundle.get("collected_at", "unknown")
    event = bundle.get("event") or {}
    pod = bundle.get("pod")
    node = bundle.get("node")
    pod_events = bundle.get("pod_events") or []
    logs = bundle.get("logs") or {}

    lines: list[str] = [
        f"# Incident Report: {event.get('reason', 'Unknown')} — {event.get('name', 'unknown')}",
        "",
        "## Incident Metadata",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| **Incident ID** | `{incident_id}` |",
        f"| **Collected At** | `{collected_at}` |",
        f"| **Namespace** | `{event.get('namespace') or 'cluster'}` |",
        f"| **Target** | `{event.get('kind', 'Unknown')}/{event.get('name', 'unknown')}` |",
        f"| **Reason** | `{event.get('reason', 'Unknown')}` |",
        f"| **Event Type** | `{event.get('type', 'Warning')}` |",
        f"| **Count** | `{event.get('count', 1)}` |",
        f"| **Message** | {event.get('message') or '(none)'} |",
        "",
    ]

    if pod:
        lines.extend(["## Pod Status", ""])
        if pod.get("error"):
            lines.append(f"> Failed to inspect pod: `{pod['error']}`")
            lines.append("")
        else:
            lines.extend(
                [
                    f"- **Phase:** `{pod.get('phase')}`",
                    f"- **Node:** `{pod.get('node_name') or 'unscheduled'}`",
                    f"- **Pod IP:** `{pod.get('pod_ip') or 'N/A'}`",
                    f"- **Start Time:** `{pod.get('start_time') or 'N/A'}`",
                    "",
                ]
            )

            containers = pod.get("containers") or []
            if containers:
                lines.extend(
                    [
                        "### Container Statuses",
                        "",
                        "| Container | Image | Ready | Restarts | Current State | Last State |",
                        "| --- | --- | --- | --- | --- | --- |",
                    ]
                )
                for cs in containers:
                    lines.append(
                        f"| `{cs.get('name')}` "
                        f"| `{cs.get('image')}` "
                        f"| `{cs.get('ready')}` "
                        f"| `{cs.get('restart_count', 0)}` "
                        f"| {_format_state_summary(cs.get('state') or {})} "
                        f"| {_format_state_summary(cs.get('last_state') or {})} |"
                    )
                lines.append("")

    if node:
        lines.extend([f"## Node Conditions (`{node.get('name', 'unknown')}`)", ""])
        if node.get("error"):
            lines.append(f"> Failed to inspect node: `{node['error']}`")
            lines.append("")
        else:
            conditions = node.get("conditions") or {}
            if conditions:
                lines.extend(
                    [
                        "| Condition | Status | Reason | Message |",
                        "| --- | --- | --- | --- |",
                    ]
                )
                for cond_type, details in conditions.items():
                    lines.append(
                        f"| `{cond_type}` "
                        f"| `{details.get('status')}` "
                        f"| `{details.get('reason') or ''}` "
                        f"| {details.get('message') or ''} |"
                    )
                lines.append("")
            else:
                lines.extend(["_No tracked node conditions reported._", ""])

    if pod_events:
        lines.extend(["## Recent Pod Events", ""])
        lines.extend(
            [
                "| Last Seen | Type | Reason | Count | Message |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for ev in pod_events:
            lines.append(
                f"| `{ev.get('last_timestamp') or 'N/A'}` "
                f"| `{ev.get('type') or ''}` "
                f"| `{ev.get('reason') or ''}` "
                f"| `{ev.get('count', 1)}` "
                f"| {ev.get('message') or ''} |"
            )
        lines.append("")

    if logs:
        lines.extend(["## Container Logs", ""])
        for container_name, container_logs in logs.items():
            lines.extend(
                [
                    f"### Container: `{container_name}`",
                    "",
                    "#### Current Logs",
                    "```text",
                    (container_logs.get("current") or "").rstrip(),
                    "```",
                    "",
                    "#### Previous Logs",
                    "```text",
                    (container_logs.get("previous") or "").rstrip(),
                    "```",
                    "",
                ]
            )

    return "\n".join(lines).rstrip() + "\n"
