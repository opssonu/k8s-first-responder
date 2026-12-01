"""Unit tests for Phase 2 Kubernetes First-Responder Operator modules."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from kubernetes import config as k8s_config
from kubernetes.client.exceptions import ApiException

from src.collector import collect_diagnostics, collect_pod_events, fetch_container_logs
from src.main import (
    ACTIONABLE_REASONS,
    FirstResponderOperator,
    HealthServer,
    TTLCache,
    _env_int,
    extract_actionable_event,
    load_kube_client,
)
from src.reporter import format_json_report, format_markdown_report
from src.sinks import LocalDiskSink, S3Sink, build_sinks


def _make_event(
    *,
    event_type: str = "Warning",
    reason: str = "OOMKilled",
    kind: str = "Pod",
    name: str = "oom-demo",
    namespace: str = "default",
    message: str = "Container killed due to OOM",
    count: int = 2,
) -> SimpleNamespace:
    now = datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
    return SimpleNamespace(
        type=event_type,
        reason=reason,
        message=message,
        count=count,
        first_timestamp=now,
        last_timestamp=now,
        event_time=None,
        involved_object=SimpleNamespace(kind=kind, name=name, namespace=namespace),
        metadata=SimpleNamespace(namespace=namespace, resource_version="42"),
    )


def _make_mock_v1(*, previous_log_status: int | None = None) -> MagicMock:
    v1 = MagicMock()
    now = datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc)

    pod = SimpleNamespace(
        spec=SimpleNamespace(
            node_name="minikube",
            containers=[SimpleNamespace(name="app")],
        ),
        status=SimpleNamespace(
            phase="Running",
            pod_ip="10.244.0.12",
            host_ip="192.168.49.2",
            start_time=now,
            conditions=[
                SimpleNamespace(type="Ready", status="False", reason="ContainersNotReady", message="restarting"),
            ],
            init_container_statuses=[],
            container_statuses=[
                SimpleNamespace(
                    name="app",
                    image="busybox:1.36",
                    ready=False,
                    restart_count=3,
                    state=SimpleNamespace(
                        running=None,
                        waiting=SimpleNamespace(reason="CrashLoopBackOff", message="back-off 10s"),
                        terminated=None,
                    ),
                    last_state=SimpleNamespace(
                        running=None,
                        waiting=None,
                        terminated=SimpleNamespace(
                            exit_code=137,
                            signal=9,
                            reason="OOMKilled",
                            message="Out of memory",
                            started_at=now,
                            finished_at=now,
                        ),
                    ),
                )
            ],
        ),
    )
    v1.read_namespaced_pod.return_value = pod

    def _read_log(**kwargs):
        if kwargs.get("previous"):
            if previous_log_status is not None:
                raise ApiException(status=previous_log_status, reason="Bad Request")
            return "fatal: out of memory\n"
        return "starting app...\n"

    v1.read_namespaced_pod_log.side_effect = _read_log

    v1.list_namespaced_event.return_value = SimpleNamespace(
        items=[
            SimpleNamespace(
                type="Warning",
                reason="BackOff",
                message="Back-off restarting failed container",
                count=3,
                source=SimpleNamespace(component="kubelet"),
                first_timestamp=now,
                last_timestamp=now,
                event_time=None,
            )
        ]
    )

    v1.read_node.return_value = SimpleNamespace(
        spec=SimpleNamespace(unschedulable=False),
        status=SimpleNamespace(
            conditions=[
                SimpleNamespace(
                    type="MemoryPressure",
                    status="False",
                    reason="KubeletHasSufficientMemory",
                    message="kubelet has sufficient memory available",
                    last_transition_time=now,
                ),
                SimpleNamespace(
                    type="DiskPressure",
                    status="False",
                    reason="KubeletHasNoDiskPressure",
                    message="kubelet has no disk pressure",
                    last_transition_time=now,
                ),
                SimpleNamespace(
                    type="PIDPressure",
                    status="False",
                    reason="KubeletHasSufficientPID",
                    message="kubelet has sufficient PID available",
                    last_transition_time=now,
                ),
                SimpleNamespace(
                    type="Ready",
                    status="True",
                    reason="KubeletReady",
                    message="kubelet is posting ready status",
                    last_transition_time=now,
                ),
            ]
        ),
    )
    return v1


class TestTTLCache(unittest.TestCase):
    def test_deduplicates_within_ttl_and_expires(self) -> None:
        now = 100.0
        cache = TTLCache(ttl_seconds=300, clock=lambda: now)
        key = ("default", "pod-a", "BackOff")

        self.assertTrue(cache.should_process(key))
        self.assertFalse(cache.should_process(key))

        now = 399.9
        self.assertFalse(cache.should_process(key))

        now = 400.0
        self.assertTrue(cache.should_process(key))


class TestEventFiltering(unittest.TestCase):
    def test_filters_non_warning_and_non_actionable_reasons(self) -> None:
        self.assertIsNone(extract_actionable_event(_make_event(event_type="Normal", reason="BackOff")))
        self.assertIsNone(extract_actionable_event(_make_event(event_type="Warning", reason="Pulling")))

    def test_accepts_all_actionable_reasons(self) -> None:
        self.assertIn("OOMKilling", ACTIONABLE_REASONS)
        for reason in ACTIONABLE_REASONS:
            info = extract_actionable_event(_make_event(reason=reason))
            self.assertIsNotNone(info)
            self.assertEqual(info["reason"], reason)

    def test_env_int_handles_unset_and_blank_values(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_env_int("COOLDOWN_SECONDS", 300), 300)
        with patch.dict(os.environ, {"COOLDOWN_SECONDS": "   "}, clear=True):
            self.assertEqual(_env_int("COOLDOWN_SECONDS", 300), 300)
        with patch.dict(os.environ, {"COOLDOWN_SECONDS": "120"}, clear=True):
            self.assertEqual(_env_int("COOLDOWN_SECONDS", 300), 120)

    def test_namespace_filtering_allows_node_events(self) -> None:
        watched = {"prod"}
        self.assertIsNone(extract_actionable_event(_make_event(namespace="dev"), watched))
        self.assertIsNotNone(extract_actionable_event(_make_event(namespace="prod"), watched))
        self.assertIsNotNone(
            extract_actionable_event(
                _make_event(kind="Node", name="minikube", namespace="", reason="NodeNotReady"),
                watched,
            )
        )


class TestKubeconfigLoading(unittest.TestCase):
    @patch("src.main.client.CoreV1Api")
    @patch("src.main.config.load_kube_config")
    @patch("src.main.config.load_incluster_config")
    def test_falls_back_to_local_kubeconfig(
        self,
        mock_incluster: MagicMock,
        mock_local: MagicMock,
        mock_core_v1: MagicMock,
    ) -> None:
        mock_incluster.side_effect = k8s_config.ConfigException("not in cluster")
        load_kube_client()
        mock_incluster.assert_called_once()
        mock_local.assert_called_once()
        mock_core_v1.assert_called_once()


class TestCollectorReporterSink(unittest.TestCase):
    def test_previous_logs_400_handled_gracefully(self) -> None:
        v1 = _make_mock_v1(previous_log_status=400)
        result = fetch_container_logs(v1, "default", "oom-demo", "app", previous=True)
        self.assertEqual(result, "(no previous container logs available)")

    def test_end_to_end_handle_event_writes_json_and_md_and_deduplicates(self) -> None:
        v1 = _make_mock_v1()
        with tempfile.TemporaryDirectory() as tmpdir:
            sink = LocalDiskSink(base_dir=tmpdir)
            cache = TTLCache(ttl_seconds=300, clock=lambda: 1000.0)
            op = FirstResponderOperator(v1=v1, sinks=[sink], dedup_cache=cache)

            event = _make_event(reason="OOMKilled")
            bundle = op.handle_event(event)
            self.assertIsNotNone(bundle)

            # Second identical event within cooldown should be skipped
            self.assertIsNone(op.handle_event(event))

            json_files = list(Path(tmpdir).glob("*.json"))
            md_files = list(Path(tmpdir).glob("*.md"))
            self.assertEqual(len(json_files), 1)
            self.assertEqual(len(md_files), 1)

            parsed = json.loads(json_files[0].read_text(encoding="utf-8"))
            self.assertEqual(parsed["pod"]["containers"][0]["last_state"]["exit_code"], 137)
            self.assertEqual(parsed["node"]["conditions"]["MemoryPressure"]["status"], "False")
            self.assertIn("fatal: out of memory", parsed["logs"]["app"]["previous"])

            md_text = md_files[0].read_text(encoding="utf-8")
            self.assertIn("# Incident Report: OOMKilled", md_text)
            self.assertIn("exit=137", md_text)
            self.assertIn("MemoryPressure", md_text)
            self.assertIn("#### Previous Logs", md_text)

    def test_formatters_work_directly(self) -> None:
        v1 = _make_mock_v1(previous_log_status=404)
        event_info = extract_actionable_event(_make_event(reason="BackOff"))
        assert event_info is not None
        bundle = collect_diagnostics(v1, event_info)
        self.assertIn('"incident_id"', format_json_report(bundle))
        self.assertIn("(no previous container logs available)", format_markdown_report(bundle))

    def test_node_not_ready_uses_cluster_namespace_and_collects_node(self) -> None:
        v1 = _make_mock_v1()
        event_info = extract_actionable_event(
            _make_event(kind="Node", name="minikube", namespace="", reason="NodeNotReady")
        )
        assert event_info is not None
        bundle = collect_diagnostics(v1, event_info)

        self.assertIn("_cluster_minikube_NodeNotReady", bundle["incident_id"])
        self.assertIsNone(bundle["pod"])
        self.assertEqual(bundle["node"]["name"], "minikube")
        v1.read_node.assert_called_once_with(name="minikube")

    def test_collect_pod_events_scopes_by_kind_pod(self) -> None:
        v1 = _make_mock_v1()
        collect_pod_events(v1, "default", "oom-demo")
        v1.list_namespaced_event.assert_called_once_with(
            namespace="default",
            field_selector="involvedObject.name=oom-demo,involvedObject.kind=Pod",
        )

    def test_init_containers_collected_and_rendered(self) -> None:
        v1 = _make_mock_v1()
        now = datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        pod = v1.read_namespaced_pod.return_value
        pod.spec.init_containers = [SimpleNamespace(name="init-db")]
        pod.status.init_container_statuses = [
            SimpleNamespace(
                name="init-db",
                image="busybox:1.36",
                ready=False,
                restart_count=1,
                state=SimpleNamespace(
                    running=None,
                    waiting=SimpleNamespace(reason="CrashLoopBackOff", message="waiting"),
                    terminated=None,
                ),
                last_state=SimpleNamespace(
                    running=None,
                    waiting=None,
                    terminated=SimpleNamespace(
                        exit_code=1,
                        signal=None,
                        reason="Error",
                        message="init failed",
                        started_at=now,
                        finished_at=now,
                    ),
                ),
            )
        ]
        event_info = extract_actionable_event(_make_event(reason="BackOff"))
        assert event_info is not None
        bundle = collect_diagnostics(v1, event_info)

        self.assertIn("init-db", bundle["logs"])
        self.assertIn("app", bundle["logs"])
        md = format_markdown_report(bundle)
        self.assertIn("### Init Container Statuses", md)
        self.assertIn("### Container: `init-db`", md)

    def test_markdown_escapes_table_cells_and_backtick_fences(self) -> None:
        bundle = {
            "incident_id": "20260115T120000Z_default_demo_BackOff",
            "collected_at": "2026-01-15T12:00:00+00:00",
            "event": {
                "namespace": "default",
                "kind": "Pod",
                "name": "demo",
                "reason": "BackOff",
                "type": "Warning",
                "count": 2,
                "message": "line1 | pipe\nline2",
            },
            "pod": None,
            "node": None,
            "pod_events": [
                {
                    "last_timestamp": "2026-01-15T12:00:00+00:00",
                    "type": "Warning",
                    "reason": "BackOff",
                    "count": 2,
                    "message": "ev | a\nb",
                }
            ],
            "logs": {
                "app": {
                    "current": "before\n```\ninside\n```\nafter",
                    "previous": "(no previous container logs available)",
                }
            },
        }
        md = format_markdown_report(bundle)
        self.assertIn("line1 \\| pipe line2", md)
        self.assertIn("ev \\| a b", md)
        self.assertIn("````text\nbefore\n```\ninside\n```\nafter\n````", md)


class TestHealthServer(unittest.TestCase):
    def test_healthz_and_readyz_lifecycle(self) -> None:
        v1 = _make_mock_v1()
        op = FirstResponderOperator(v1=v1, sinks=[])
        server = HealthServer(op, host="127.0.0.1", port=0)
        server.start()
        try:
            base = f"http://127.0.0.1:{server.port}"

            # Alive before ready, not yet ready
            with urllib.request.urlopen(f"{base}/healthz") as resp:
                self.assertEqual(resp.status, 200)
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base}/readyz")
            self.assertEqual(ctx.exception.code, 503)

            # Mark ready
            op._ready.set()
            with urllib.request.urlopen(f"{base}/readyz") as resp:
                self.assertEqual(resp.status, 200)

            # Shutdown flips both to 503
            op.request_shutdown()
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base}/healthz")
            self.assertEqual(ctx.exception.code, 503)
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base}/readyz")
            self.assertEqual(ctx.exception.code, 503)
        finally:
            server.stop()


class TestS3Sink(unittest.TestCase):
    def test_uploads_partitioned_json_and_markdown_with_sse(self) -> None:
        mock_s3 = MagicMock()
        sink = S3Sink(bucket="my-incidents-bucket", prefix="prod/incidents", s3_client=mock_s3)
        bundle = {
            "incident_id": "20260115T120000Z_default_oom-demo_OOMKilled",
            "collected_at": "2026-01-15T12:00:00+00:00",
        }

        result = sink.write(bundle, '{"ok": true}', "# Report\n")

        self.assertEqual(
            result["json"],
            "s3://my-incidents-bucket/prod/incidents/2026/01/15/20260115T120000Z_default_oom-demo_OOMKilled.json",
        )
        self.assertEqual(
            result["markdown"],
            "s3://my-incidents-bucket/prod/incidents/2026/01/15/20260115T120000Z_default_oom-demo_OOMKilled.md",
        )
        self.assertEqual(mock_s3.put_object.call_count, 2)
        for call in mock_s3.put_object.call_args_list:
            self.assertEqual(call.kwargs["ServerSideEncryption"], "AES256")

    def test_build_sinks_skips_s3_when_bucket_empty(self) -> None:
        sinks = build_sinks(incident_dir="/tmp/incidents", s3_bucket="")
        self.assertEqual(len(sinks), 1)
        self.assertIsInstance(sinks[0], LocalDiskSink)


if __name__ == "__main__":
    unittest.main()
