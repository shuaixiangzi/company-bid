"""Persistent platform events and OpenTelemetry spans with bounded metadata."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from uuid import UUID

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter, SpanExportResult

from ..observability import utc_now
from ..storage import json_bytes


_logger = logging.getLogger(__name__)


class PlatformObserver:
    def __init__(self, directory: Path, *, exporter: SpanExporter | None = None) -> None:
        self._directory = directory
        self._lock = RLock()
        self._event_failed = False
        self._trace_failed = False
        self._export_failed = False
        self._remote_enabled = exporter is not None
        self._provider = TracerProvider(resource=Resource({"service.name": "company-bid-platform"}))
        self._provider.add_span_processor(SimpleSpanProcessor(_FileExporter(self)))
        if exporter is not None:
            self._provider.add_span_processor(BatchSpanProcessor(_RemoteExporter(self, exporter)))
        self._tracer = self._provider.get_tracer("company_bid.platform")

    @contextmanager
    def api_span(self, request_id: UUID):
        with self._tracer.start_as_current_span(
            "platform.api.request",
            attributes={"request_id": str(request_id)},
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            yield span

    def record_request(self, *, span, request_id: UUID, route: str, status: int, elapsed_ms: int, run: dict) -> None:
        attributes = {"route": route, "http_status": status, "elapsed_ms": elapsed_ms}
        for key in ("project_id", "run_id", "job_id", "artifact_id", "artifact_role"):
            if run.get(key) is not None:
                attributes[key] = str(run[key])
        for key, value in attributes.items():
            span.set_attribute(key, value)
        if status >= 500:
            from opentelemetry.trace import Status, StatusCode

            span.set_status(Status(StatusCode.ERROR))
        trace_id, span_id = span_identity(span)
        self._write("events.jsonl", {
            "time": utc_now(),
            "event": "api.request",
            "request_id": str(request_id),
            "trace_id": trace_id,
            "span_id": span_id,
            **attributes,
        }, failure="_event_failed")

    def _write(self, filename: str, value: dict, *, failure: str) -> bool:
        with self._lock:
            try:
                path = self._directory / filename
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("ab") as handle:
                    handle.write(json_bytes(value) + b"\n")
                    handle.flush()
            except Exception:
                self._mark_failure(failure)
                return False
            return True

    def _mark_failure(self, failure: str) -> None:
        with self._lock:
            if not getattr(self, failure):
                setattr(self, failure, True)
                _logger.error("platform.observability.%s", failure.removeprefix("_"))

    def health(self) -> dict:
        with self._lock:
            export = "disabled"
            if self._remote_enabled:
                export = "failed" if self._export_failed else "enabled"
            return {
                "events": "write_failed" if self._event_failed else "captured",
                "spans": "write_failed" if self._trace_failed else "captured",
                "otel_export": export,
            }

    def close(self) -> None:
        try:
            if not self._provider.force_flush(timeout_millis=2000):
                self._mark_failure("_export_failed")
            self._provider.shutdown()
        except Exception:
            self._mark_failure("_export_failed")


def span_identity(span) -> tuple[str | None, str | None]:
    context = span.get_span_context()
    if not context.is_valid:
        return None, None
    return f"{context.trace_id:032x}", f"{context.span_id:016x}"


class _FileExporter(SpanExporter):
    def __init__(self, observer: PlatformObserver) -> None:
        self._observer = observer

    def export(self, spans):
        persisted = True
        for span in spans:
            context = span.context
            if not self._observer._write("spans.jsonl", {
                "name": span.name,
                "trace_id": f"{context.trace_id:032x}",
                "span_id": f"{context.span_id:016x}",
                "start_time_unix_nano": span.start_time,
                "end_time_unix_nano": span.end_time,
                "status": span.status.status_code.name,
                "attributes": dict(span.attributes),
                "service_name": "company-bid-platform",
            }, failure="_trace_failed"):
                persisted = False
        return SpanExportResult.SUCCESS if persisted else SpanExportResult.FAILURE


class _RemoteExporter(SpanExporter):
    def __init__(self, observer: PlatformObserver, target: SpanExporter) -> None:
        self._observer = observer
        self._target = target

    def export(self, spans):
        try:
            result = self._target.export(spans)
        except Exception:
            result = SpanExportResult.FAILURE
        if result != SpanExportResult.SUCCESS:
            self._observer._mark_failure("_export_failed")
        return result

    def shutdown(self) -> None:
        try:
            self._target.shutdown()
        except Exception:
            self._observer._mark_failure("_export_failed")
