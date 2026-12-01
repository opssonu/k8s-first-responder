"""Structured JSON and Markdown incident report formatters."""

from __future__ import annotations

import json
import re
from typing import Any

_BACKTICK_RUN_RE = re.compile(r"`+")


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


def _escape_md_cell(value: Any) -> str:
    """Sanitize a value for safe rendering inside a Markdown table cell."""
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ")
    return text.replace("|", "\\|")


def _render_fenced_block(content: str, lang: str = "text") -> list[str]:
    """Render a fenced code block using a fence longer than any backtick run in content."""
    body = (content or "").rstrip()
    runs = _BACKTICK_RUN_RE.findall(body)
    fence_len = max((len(run) for run in runs), default=0) + 1
    fence = "`" * max(3, fence_len)
    return [f"{fence}{lang}", body, fence]


def _render_container_table(heading: str, containers: list[dict[str, Any]]) -> list[str]:
    """Render a Markdown table for container or init container statuses."""
    lines: list[str] = [
        heading,
        "",
        "| Container | Image | Ready | Restarts | Current State | Last State |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for cs in containers:
        lines.append(
            f"| `{_escape_md_cell(cs.get('name'))}` "
            f"| `{_escape_md_cell(cs.get('image'))}` "
            f"| `{cs.get('ready')}` "
            f"| `{cs.get('restart_count', 0)}` "
            f"| {_escape_md_cell(_format_state_summary(cs.get('state') or {}))} "
            f"| {_escape_md_cell(_format_state_summary(cs.get('last_state') or {}))} |"
        )
    lines.append("")
    return lines


def format_markdown_report(bundle: dict[str, Any]) -> str:
    """Render a human-readable Markdown incident triage report."""
    incident_id = bundle.get("incident_id", "unknown")
    collected_at = bundle.get("collected_at", "unknown")
    event = bundle.get("event") or {}
    pod = bundle.get("pod")
    node = bundle.get("node")
    pod_events = bundle.get("pod_events") or []
    logs = bundle.get("logs") or {}

    target_label = f"{_escape_md_cell(event.get('kind', 'Unknown'))}/{_escape_md_cell(event.get('name', 'unknown'))}"

    lines: list[str] = [
        f"# Incident Report: {event.get('reason', 'Unknown')} — {event.get('name', 'unknown')}",
        "",
        "## Incident Metadata",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| **Incident ID** | `{_escape_md_cell(incident_id)}` |",
        f"| **Collected At** | `{_escape_md_cell(collected_at)}` |",
        f"| **Namespace** | `{_escape_md_cell(event.get('namespace') or 'cluster')}` |",
        f"| **Target** | `{target_label}` |",
        f"| **Reason** | `{_escape_md_cell(event.get('reason', 'Unknown'))}` |",
        f"| **Event Type** | `{_escape_md_cell(event.get('type', 'Warning'))}` |",
        f"| **Count** | `{event.get('count', 1)}` |",
        f"| **Message** | {_escape_md_cell(event.get('message') or '(none)')} |",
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

            init_containers = pod.get("init_containers") or []
            if init_containers:
                lines.extend(_render_container_table("### Init Container Statuses", init_containers))

            containers = pod.get("containers") or []
            if containers:
                lines.extend(_render_container_table("### Container Statuses", containers))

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
                        f"| `{_escape_md_cell(cond_type)}` "
                        f"| `{_escape_md_cell(details.get('status'))}` "
                        f"| `{_escape_md_cell(details.get('reason') or '')}` "
                        f"| {_escape_md_cell(details.get('message') or '')} |"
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
                f"| `{_escape_md_cell(ev.get('last_timestamp') or 'N/A')}` "
                f"| `{_escape_md_cell(ev.get('type') or '')}` "
                f"| `{_escape_md_cell(ev.get('reason') or '')}` "
                f"| `{ev.get('count', 1)}` "
                f"| {_escape_md_cell(ev.get('message') or '')} |"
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
                    *_render_fenced_block(container_logs.get("current") or ""),
                    "",
                    "#### Previous Logs",
                    *_render_fenced_block(container_logs.get("previous") or ""),
                    "",
                ]
            )

    return "\n".join(lines).rstrip() + "\n"
