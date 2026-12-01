"""Output sinks for persisting incident triage reports."""

from __future__ import annotations

import logging
import re
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _sanitize_filename(value: str) -> str:
    """Replace characters that are unsafe in filenames with underscores."""
    sanitized = _SAFE_FILENAME_RE.sub("_", value).strip("._")
    return sanitized or "incident"


class IncidentSink(ABC):
    """Abstract interface for incident report destinations."""

    @abstractmethod
    def write(
        self,
        bundle: dict[str, Any],
        json_report: str,
        markdown_report: str,
    ) -> dict[str, str]:
        """Persist JSON and Markdown reports and return written locations."""


class LocalDiskSink(IncidentSink):
    """Writes structured JSON and Markdown reports to a local directory."""

    def __init__(self, base_dir: str | Path = "/tmp/incidents") -> None:
        self.base_dir = Path(base_dir)

    def write(
        self,
        bundle: dict[str, Any],
        json_report: str,
        markdown_report: str,
    ) -> dict[str, str]:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        stem = _sanitize_filename(str(bundle.get("incident_id", "incident")))

        json_path = self.base_dir / f"{stem}.json"
        md_path = self.base_dir / f"{stem}.md"

        json_path.write_text(json_report, encoding="utf-8")
        md_path.write_text(markdown_report, encoding="utf-8")

        logger.info("Wrote incident reports to %s and %s", json_path, md_path)
        return {
            "json": str(json_path),
            "markdown": str(md_path),
        }


class S3Sink(IncidentSink):
    """Uploads structured JSON and Markdown incident reports to AWS S3."""

    def __init__(
        self,
        bucket: str,
        prefix: str = "incidents",
        s3_client: Any | None = None,
    ) -> None:
        if not bucket:
            raise ValueError("S3 bucket name must be non-empty")
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        if s3_client is not None:
            self._s3 = s3_client
        else:
            import boto3

            self._s3 = boto3.client("s3")

    def _object_key(self, bundle: dict[str, Any], ext: str) -> str:
        """Build a date-partitioned S3 key: <prefix>/YYYY/MM/DD/<incident_id>.<ext>."""
        collected_at = bundle.get("collected_at")
        try:
            dt = datetime.fromisoformat(str(collected_at).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            dt = datetime.now(timezone.utc)

        date_partition = dt.strftime("%Y/%m/%d")
        stem = _sanitize_filename(str(bundle.get("incident_id", "incident")))
        parts = [p for p in (self.prefix, date_partition, f"{stem}.{ext}") if p]
        return "/".join(parts)

    def write(
        self,
        bundle: dict[str, Any],
        json_report: str,
        markdown_report: str,
    ) -> dict[str, str]:
        json_key = self._object_key(bundle, "json")
        md_key = self._object_key(bundle, "md")

        self._s3.put_object(
            Bucket=self.bucket,
            Key=json_key,
            Body=json_report.encode("utf-8"),
            ContentType="application/json",
            ServerSideEncryption="AES256",
        )
        self._s3.put_object(
            Bucket=self.bucket,
            Key=md_key,
            Body=markdown_report.encode("utf-8"),
            ContentType="text/markdown; charset=utf-8",
            ServerSideEncryption="AES256",
        )

        json_uri = f"s3://{self.bucket}/{json_key}"
        md_uri = f"s3://{self.bucket}/{md_key}"
        logger.info("Uploaded incident reports to %s and %s", json_uri, md_uri)
        return {
            "json": json_uri,
            "markdown": md_uri,
        }


def build_sinks(
    incident_dir: str | Path = "/tmp/incidents",
    s3_bucket: str | None = None,
    s3_prefix: str = "incidents",
) -> list[IncidentSink]:
    """Construct the active sink pipeline from runtime configuration."""
    sinks: list[IncidentSink] = [LocalDiskSink(base_dir=incident_dir)]
    if s3_bucket and s3_bucket.strip():
        sinks.append(S3Sink(bucket=s3_bucket.strip(), prefix=s3_prefix))
    return sinks
