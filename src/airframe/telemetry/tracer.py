"""Hierarchical audit tracing.

W3C-compatible trace_id/span_id propagation across asyncio tasks using
contextvars, JSONL span streaming, and an optional OpenTelemetry bridge.

Cost defaults (#61): tracing is on by default in ``Harness``, so it
must be cheap — no fsync per span (buffered append, flushed to the OS
per span; fsync on ``flush()``/``close()`` or opt-in ``fsync=True``),
in-memory spans bounded by ``max_spans``, and the trace directory/file
created lazily on the first span, so constructing a ``Harness`` that
never runs creates nothing.
"""

from __future__ import annotations

import math
import os
import re
import threading
import time
import uuid
import weakref
from collections import deque
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Any, Literal, TextIO

from pydantic import BaseModel, Field, field_validator, model_validator

from airframe.governance.errors import AuditWriteError

SpanKind = Literal["root", "supervisor", "worker", "model", "tool", "sensor"]
SpanStatus = Literal["OK", "ERROR"]

# Bounds for agent-controlled strings (#70): a 1MB tool name must not
# write a multi-MB audit line. Caps are generous for real names/reasons.
MAX_SPAN_NAME = 512
MAX_ATTRIBUTE_KEY = 256
MAX_ATTRIBUTE_VALUE = 2048
MAX_ERROR = 2048
MAX_ATTRIBUTES = 64
MAX_COLLECTION_ITEMS = 64
_TRUNCATION_MARKER = "\u2026[truncated]"
# 9999-12-31T23:59:59.999999999Z in ns: largest start/end we keep, so
# duration/iso conversion can never overflow on hostile timestamps.
MAX_NS = 253_402_300_799_999_999_999


def _truncate(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    return text[: cap - len(_TRUNCATION_MARKER)] + _TRUNCATION_MARKER


def _safe_text(value: Any, cap: int) -> str:
    if isinstance(value, int) and not isinstance(value, bool) \
            and value.bit_length() > 4096:
        return f"<int with {value.bit_length()} bits>"
    try:
        text = value if isinstance(value, str) else str(value)
    except Exception:  # noqa: BLE001 - str() of hostile objects
        text = f"<{type(value).__name__}>"
    return _truncate(text, cap)


def _sanitize_value(value: Any, _depth: int = 0) -> Any:
    """Bounded, JSON-safe copy of an attribute value."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return _truncate(value, MAX_ATTRIBUTE_VALUE)
    if isinstance(value, int):
        if value.bit_length() > 4096:
            return f"<int with {value.bit_length()} bits>"
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if _depth > 6:
        return _TRUNCATION_MARKER
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in list(value.items())[:MAX_ATTRIBUTES]:
            out[_safe_text(key, MAX_ATTRIBUTE_KEY)] = _sanitize_value(
                item, _depth + 1
            )
        if len(value) > MAX_ATTRIBUTES:
            out[_TRUNCATION_MARKER] = f"{len(value) - MAX_ATTRIBUTES} more keys"
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        out_list = [
            _sanitize_value(item, _depth + 1)
            for item in items[:MAX_COLLECTION_ITEMS]
        ]
        if len(items) > MAX_COLLECTION_ITEMS:
            out_list.append(
                f"{_TRUNCATION_MARKER} {len(items) - MAX_COLLECTION_ITEMS} more items"
            )
        return out_list
    if isinstance(value, (bytes, bytearray)):
        return _truncate(
            bytes(value).decode("utf-8", errors="replace"), MAX_ATTRIBUTE_VALUE
        )
    return _safe_text(value, MAX_ATTRIBUTE_VALUE)


def _sanitize_attributes(attributes: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in list(attributes.items())[:MAX_ATTRIBUTES]:
        out[_safe_text(key, MAX_ATTRIBUTE_KEY)] = _sanitize_value(value)
    if len(attributes) > MAX_ATTRIBUTES:
        out[_TRUNCATION_MARKER] = f"{len(attributes) - MAX_ATTRIBUTES} more keys"
    return out


def _coerce_ns(value: Any) -> int:
    """Tolerant timestamp: bool/float/str/negative/huge never crash."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return min(max(value, 0), MAX_NS)
    if isinstance(value, float):
        if not math.isfinite(value):
            return 0
        return min(max(int(value), 0), MAX_NS)
    if isinstance(value, str):
        try:
            return _coerce_ns(int(value.strip()))
        except ValueError:
            try:
                return _coerce_ns(float(value.strip()))
            except ValueError:
                return 0
    return 0


def _attributes_indicate_error(attributes: dict[str, Any]) -> bool:
    decision = attributes.get("decision")
    if isinstance(decision, str):
        # Exact DENY (or an enum rendering ending in .DENY).
        normalised = decision.strip().upper()
        if normalised == "DENY" or normalised.endswith(".DENY"):
            return True
    reason_code = attributes.get("reason_code")
    if isinstance(reason_code, str):
        code = reason_code.strip().lower()
        if code == "execution_error" or code.endswith(".execution_error"):
            return True
    return False


class SpanRecord(BaseModel):
    """Serializable W3C-compatible span entry persisted to JSONL trace logs."""

    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    name: str
    kind: SpanKind = "root"
    start_ns: int
    end_ns: int
    status: SpanStatus = "OK"
    error: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("name", "trace_id", "span_id", mode="after")
    @classmethod
    def _bound_name(cls, value: str) -> str:
        return _truncate(value, MAX_SPAN_NAME)

    @field_validator("parent_span_id", "error", mode="after")
    @classmethod
    def _bound_optional(cls, value: str | None) -> str | None:
        return _truncate(value, MAX_ERROR) if value is not None else None

    @field_validator("start_ns", "end_ns", mode="before")
    @classmethod
    def _tolerant_ns(cls, value: Any) -> int:
        return _coerce_ns(value)

    @field_validator("attributes", mode="after")
    @classmethod
    def _bound_attributes(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _sanitize_attributes(value)

    @model_validator(mode="after")
    def _deny_is_error(self) -> "SpanRecord":
        # A DENY / execution_error span is not a success, even when no
        # exception propagated (the runner records the decision as an
        # attribute and returns normally).
        if _attributes_indicate_error(self.attributes):
            self.status = "ERROR"
        return self

    @property
    def duration_ms(self) -> float:
        return max(0.0, (self.end_ns - self.start_ns) / 1_000_000.0)


_CURRENT_TRACER: ContextVar[AirframeTracer | None] = ContextVar("airframe_current_tracer", default=None)
_CURRENT_SPAN_ID: ContextVar[str | None] = ContextVar("airframe_current_span_id", default=None)


def _try_get_otel_tracer() -> Any:
    """Optional OpenTelemetry bridge, opt-in only.

    Activates only when AIRFRAME_OTEL=1 or OTEL_EXPORTER_OTLP_ENDPOINT is
    set. Merely having opentelemetry installed (common in dev envs) must
    not make Airframe export spans to a default localhost collector.
    """
    if os.environ.get("AIRFRAME_OTEL") != "1" and not os.environ.get(
        "OTEL_EXPORTER_OTLP_ENDPOINT"
    ):
        return None
    try:
        from opentelemetry import trace as otel_trace
        get_tracer = getattr(otel_trace, "get_tracer", None)
        return get_tracer("airframe") if get_tracer else None
    except Exception:
        return None


def get_active_tracer() -> AirframeTracer | None:
    """Return the active AirframeTracer bound in the current async/sync context."""
    return _CURRENT_TRACER.get()


class _SpanContext:
    """Dual sync/async context manager managing span lifecycle and contextvar propagation."""

    def __init__(
        self,
        tracer: AirframeTracer,
        name: str,
        kind: SpanKind,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        self.tracer = tracer
        self.name = _safe_text(name, MAX_SPAN_NAME)
        self.kind = kind
        self.attributes = _sanitize_attributes(dict(attributes or {}))
        self.span_id = uuid.uuid4().hex[:16]
        self.parent_span_id: str | None = None
        self.start_ns: int = 0
        self._tracer_token: Token[AirframeTracer | None] | None = None
        self._span_token: Token[str | None] | None = None
        self._otel_cm: Any = None
        self._otel_span: Any = None

    def set_attribute(self, key: str, value: Any) -> None:
        bounded_key = _safe_text(key, MAX_ATTRIBUTE_KEY)
        if bounded_key not in self.attributes \
                and len(self.attributes) >= MAX_ATTRIBUTES:
            return
        bounded_value = _sanitize_value(value)
        self.attributes[bounded_key] = bounded_value
        if self._otel_span is not None:
            try:
                self._otel_span.set_attribute(bounded_key, bounded_value)
            except Exception:
                pass

    def __enter__(self) -> _SpanContext:
        self.parent_span_id = _CURRENT_SPAN_ID.get()
        self.start_ns = time.time_ns()
        self._tracer_token = _CURRENT_TRACER.set(self.tracer)
        self._span_token = _CURRENT_SPAN_ID.set(self.span_id)

        if self.tracer._otel_tracer is not None:
            try:
                self._otel_cm = self.tracer._otel_tracer.start_as_current_span(self.name)
                self._otel_span = self._otel_cm.__enter__()
                self._otel_span.set_attribute("airframe.kind", self.kind)
                for k, v in self.attributes.items():
                    self._otel_span.set_attribute(k, str(v))
            except Exception:
                self._otel_cm = None
                self._otel_span = None

        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        end_ns = time.time_ns()
        status: SpanStatus = (
            "ERROR"
            if exc_val is not None
            or _attributes_indicate_error(self.attributes)
            else "OK"
        )
        err_str = (
            _truncate(
                f"{type(exc_val).__name__}: "
                f"{_safe_text(exc_val, MAX_ERROR)}",
                MAX_ERROR,
            )
            if exc_val is not None
            else None
        )

        record = SpanRecord(
            trace_id=self.tracer.trace_id,
            span_id=self.span_id,
            parent_span_id=self.parent_span_id,
            name=self.name,
            kind=self.kind,
            start_ns=self.start_ns,
            end_ns=end_ns,
            status=status,
            error=err_str,
            attributes=self.attributes,
        )
        try:
            self.tracer.record_span(record)
        finally:
            if self._otel_cm is not None:
                try:
                    self._otel_cm.__exit__(exc_type, exc_val, exc_tb)
                except Exception:
                    pass
            if self._span_token is not None:
                _CURRENT_SPAN_ID.reset(self._span_token)
            if self._tracer_token is not None:
                _CURRENT_TRACER.reset(self._tracer_token)

    async def __aenter__(self) -> _SpanContext:
        return self.__enter__()

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.__exit__(exc_type, exc_val, exc_tb)


def _close_quietly(handle: TextIO) -> None:
    """Finalizer for an abandoned tracer's trace file.

    Spans are flushed to the OS on every write, so closing here
    loses nothing; it only prevents the ``ResourceWarning:
    unclosed file`` that a garbage-collected handle otherwise
    emits at an arbitrary later allocation (CI, Python 3.11).
    """
    try:
        handle.close()
    except Exception:  # noqa: BLE001 - finalizer must not raise
        pass


class AirframeTracer:
    """Streams hierarchical execution spans to a JSONL trace file.

    ``fsync=False`` (default): each span is written and flushed to the
    OS, but not fsynced — fsync happens on ``flush()``/``close()``.
    Pass ``fsync=True`` for per-span durability at per-span cost.
    ``max_spans`` bounds in-memory retention (ring buffer; the file
    keeps everything). ``None`` retains all spans in memory.
    The trace directory and file are created lazily on first span.
    """

    def __init__(
        self,
        trace_dir: str | Path = ".airframe/traces",
        trace_id: str | None = None,
        *,
        fsync: bool = False,
        max_spans: int | None = 1000,
    ) -> None:
        if max_spans is not None and max_spans < 0:
            raise ValueError("max_spans must be >= 0 or None")
        self.trace_id = trace_id or uuid.uuid4().hex
        # trace_id becomes a filename: path separators / .. would
        # write the audit trace outside trace_dir.
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", self.trace_id) \
                or ".." in self.trace_id:
            raise ValueError(
                "trace_id must be a plain filename-safe identifier"
            )
        self.trace_dir = Path(trace_dir).resolve()
        self.trace_file = self.trace_dir / f"{self.trace_id}.jsonl"
        if self.trace_file.resolve().parent != self.trace_dir:
            raise ValueError("trace_id escapes trace_dir")
        self.fsync = fsync
        self.max_spans = max_spans
        self._lock = threading.Lock()
        self._spans: deque[SpanRecord] = deque(maxlen=max_spans)
        self._file: TextIO | None = None
        self._finalizer: weakref.finalize[Any, Any] | None = None
        self._otel_tracer = _try_get_otel_tracer()

    def start_span(
        self,
        name: str,
        kind: SpanKind = "root",
        attributes: dict[str, Any] | None = None,
    ) -> _SpanContext:
        """Create a span context manager inheriting parent_span_id from contextvars."""
        return _SpanContext(tracer=self, name=name, kind=kind, attributes=attributes)

    def _ensure_open_locked(self) -> TextIO:
        if self._file is None:
            dir_existed = self.trace_dir.is_dir()
            self.trace_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not dir_existed and os.name == "posix":
                # Only tighten a directory we created; an existing
                # (e.g. caller-supplied tmp) dir keeps its permissions.
                try:
                    os.chmod(self.trace_dir, 0o700)
                except OSError:
                    pass
            fd = os.open(
                self.trace_file,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o600,
            )
            try:
                if os.name == "posix":
                    # Tighten a pre-existing loose trace file too.
                    os.fchmod(fd, 0o600)
                self._file = os.fdopen(fd, "a", encoding="utf-8")
            except BaseException:
                os.close(fd)
                raise
            # The finalizer holds the handle, so it cannot be
            # garbage-collected (with a ResourceWarning) before
            # the tracer itself is; abandoning a tracer without
            # close() then closes the file quietly.
            self._finalizer = weakref.finalize(
                self, _close_quietly, self._file
            )
            # GC only, not interpreter exit: an exit finalizer ran
            # before user atexit hooks registered earlier, closing
            # the trace under their final logging (#70). Spans are
            # flushed per write; the OS closes the handle at exit.
            self._finalizer.atexit = False
        return self._file

    def ensure_writable(self) -> None:
        """Fail closed before execution if the trace cannot be written.

        Tracing is on by default, so on a read-only filesystem
        (containers, serverless) the first governed call would
        otherwise execute the tool and only then error on the audit
        write — and a retrying framework would run the tool twice
        (#63). Opening the trace file here, before any side effect,
        surfaces that as an AuditWriteError naming the path and the
        ``trace=False`` opt-out. Idempotent and cheap once open;
        construction stays lazy (an unused Harness creates nothing).
        """
        with self._lock:
            if self._file is not None:
                if self._file.closed:
                    raise AuditWriteError(
                        "audit trace handle is closed: "
                        f"{self.trace_file}; refusing to execute "
                        "without an audit record"
                    )
                return
            try:
                self._ensure_open_locked()
            except (OSError, ValueError) as err:
                raise AuditWriteError(
                    "audit trace is not writable: "
                    f"{self.trace_file} ({type(err).__name__}: {err}); "
                    "refusing to execute without an audit record — "
                    "point trace_dir at a writable location or pass "
                    "trace=False to disable audit tracing explicitly"
                ) from err

    def record_span(self, record: SpanRecord) -> None:
        """Append a finished span to the JSONL trace log.

        Write errors propagate: a failed audit write must surface,
        never silently drop the record of a governed call.
        """
        try:
            # Re-validate so post-construction mutation cannot smuggle
            # unbounded strings past the SpanRecord caps.
            bounded = SpanRecord.model_validate(record.model_dump())
            line = bounded.model_dump_json() + "\n"
        except Exception as err:  # noqa: BLE001 - any serialisation failure
            raise AuditWriteError(
                f"audit trace record is not serializable: {self.trace_file} "
                f"({type(err).__name__}: {err})"
            ) from err
        with self._lock:
            try:
                f = self._ensure_open_locked()
                if f.closed:
                    raise AuditWriteError(
                        f"audit trace handle is closed: {self.trace_file}"
                    )
                f.write(line)
                f.flush()
                if self.fsync:
                    os.fsync(f.fileno())
            except AuditWriteError:
                raise
            except (OSError, ValueError) as err:
                raise AuditWriteError(
                    f"audit trace write failed: {self.trace_file} "
                    f"({type(err).__name__}: {err})"
                ) from err
            self._spans.append(bounded)

    def flush(self) -> None:
        """Flush buffered spans to disk (flush + fsync)."""
        with self._lock:
            if self._file is None:
                return
            try:
                if self._file.closed:
                    raise AuditWriteError(
                        f"audit trace handle is closed: {self.trace_file}"
                    )
                self._file.flush()
                os.fsync(self._file.fileno())
            except AuditWriteError:
                raise
            except (OSError, ValueError) as err:
                raise AuditWriteError(
                    f"audit trace flush failed: {self.trace_file} "
                    f"({type(err).__name__}: {err})"
                ) from err

    def close(self) -> None:
        """Flush (with fsync) and close the trace file. Idempotent;
        recording after close reopens lazily."""
        with self._lock:
            if self._file is None:
                return
            handle, self._file = self._file, None
            if self._finalizer is not None:
                self._finalizer.detach()
                self._finalizer = None
            failure: Exception | None = None
            try:
                if handle.closed:
                    raise AuditWriteError(
                        f"audit trace handle is closed: {self.trace_file}"
                    )
                handle.flush()
                os.fsync(handle.fileno())
            except AuditWriteError as err:
                failure = err
            except (OSError, ValueError) as err:
                failure = AuditWriteError(
                    f"audit trace close failed: {self.trace_file} "
                    f"({type(err).__name__}: {err})"
                )
                failure.__cause__ = err
            try:
                handle.close()
            except (OSError, ValueError) as err:
                if failure is None:
                    failure = AuditWriteError(
                        f"audit trace close failed: {self.trace_file} "
                        f"({type(err).__name__}: {err})"
                    )
                    failure.__cause__ = err
            if failure is not None:
                raise failure

    def __enter__(self) -> "AirframeTracer":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def get_spans(self) -> list[SpanRecord]:
        """Return retained in-memory spans (bounded by ``max_spans``;
        the JSONL file holds the full trace)."""
        with self._lock:
            return list(self._spans)


def load_trace(trace_path: str | Path) -> list[SpanRecord]:
    """Load recorded SpanRecord objects from a JSONL trace file.

    Streams line by line (never reads the whole file). Truncated,
    malformed and non-UTF8 lines are skipped — a crashed writer
    must not make the surviving audit trace unreadable. A missing
    file loads as ``[]``.
    """
    path = Path(trace_path).resolve()
    if not path.is_file():
        return []
    spans: list[SpanRecord] = []
    with path.open("rb") as handle:
        for raw in handle:
            if not raw.strip():
                continue
            try:
                line = raw.decode("utf-8").strip()
                if line:
                    spans.append(SpanRecord.model_validate_json(line))
            except Exception:  # noqa: BLE001 - malformed line, skip it
                continue
    return spans


def build_trace_tree(spans: list[SpanRecord]) -> dict[str, Any]:
    """Reconstruct a hierarchical trace tree from a flat list of SpanRecords."""
    nodes: dict[str, dict[str, Any]] = {}
    for s in spans:
        d = s.model_dump()
        d["duration_ms"] = s.duration_ms
        d["children"] = []
        nodes[s.span_id] = d

    roots: list[dict[str, Any]] = []
    for s in spans:
        node = nodes[s.span_id]
        if s.parent_span_id and s.parent_span_id in nodes:
            nodes[s.parent_span_id]["children"].append(node)
        else:
            roots.append(node)

    for node in nodes.values():
        node["children"].sort(key=lambda c: c["start_ns"])
    roots.sort(key=lambda r: r["start_ns"])

    return {
        "trace_id": spans[0].trace_id if spans else None,
        "span_count": len(spans),
        "roots": roots,
    }
