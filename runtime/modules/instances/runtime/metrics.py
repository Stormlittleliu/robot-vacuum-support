# -*- coding: utf-8 -*-
"""Process-local metrics registry with a Prometheus text renderer (M3.2 / C5).

The contract is frozen by the production-hardening plan (§3.2): a small
in-process registry (plain dicts + one :class:`threading.Lock`) that renders
``text/plain; version=0.0.4``.  It deliberately does **not** depend on
``prometheus_client`` so the artifact runtime stays dependency-free.

Frozen contract
---------------

* metric names and types live in :data:`COUNTERS`, :data:`GAUGES` and
  :data:`HISTOGRAMS`; any other ``name`` raises :class:`KeyError` on
  ``inc`` / ``set_gauge`` / ``observe`` (C5 keeps the vocabulary from drifting);
* label sets are frozen together with the metric: missing or unknown label
  names raise :class:`TypeError`;
* histogram buckets are :data:`BUCKETS`; ``+Inf`` is always the last bucket;
* ``rvs_build_info`` is always exactly ``1`` and holds at most one label set.

``render()`` emits ``# HELP`` / ``# TYPE`` for every frozen metric (even when
it has no samples yet), sorts labels by name, escapes label values
(``\\``, ``"``, newline), and formats numbers stably (integers without ``.0``,
floats via their shortest round-trip ``repr``, ``NaN`` / ``+Inf`` / ``-Inf``
spelled like Prometheus expects).  ``render_prometheus()`` is an alias kept for
the plan's §3.2 spelling.

``snapshot()`` is a plain, JSON-serialisable dict for tests::

    {
        "counters":   {name: [{"labels": {...}, "value": 3}, ...]},
        "gauges":     {name: [{"labels": {...}, "value": 1}, ...]},
        "histograms": {name: [{"labels": {...}, "count": 2, "sum": 0.35,
                               "buckets": {"0.005": 0, ..., "+Inf": 2}}, ...]},
    }

Every frozen metric name is present; labeled metrics only list the label sets
that were actually used.  The registry is thread safe but process local: data
is lost on restart, which is the intended "scrape the living process" model.

Owned by: M3.2 (P1-A2).  Files: ``runtime/modules/instances/runtime/metrics.py``
and ``tests/test_metrics.py``.
"""
from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from typing import Any

#: Histogram bucket upper bounds in seconds.  Frozen: only append, never edit.
BUCKETS: tuple[float, ...] = (0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 30.0, 120.0)

COUNTERS: dict[str, tuple[str, ...]] = {
    "rvs_http_requests_total": ("method", "route", "status"),
    "rvs_workers_spawned_total": (),
    "rvs_sessions_total": (),
    "rvs_turns_total": ("result",),
    "rvs_model_tokens_total": ("layer", "kind"),
    "rvs_model_requests_total": ("layer", "model"),
    "rvs_rate_limited_total": ("zone",),
    "rvs_audit_events_total": ("event", "outcome"),
}

GAUGES: dict[str, tuple[str, ...]] = {
    "rvs_http_in_flight_requests": (),
    "rvs_sse_streams_active": (),
    "rvs_workers_active": (),
    "rvs_workers_capacity": (),
    "rvs_sessions_active": (),
    "rvs_handoff_tickets": ("status",),
    "rvs_build_info": ("instance_id", "artifact_id", "version", "git_sha"),
}

HISTOGRAMS: dict[str, tuple[str, ...]] = {
    "rvs_http_request_duration_seconds": ("method", "route"),
    "rvs_turn_duration_seconds": ("result",),
}

#: ``name -> "counter" | "gauge" | "histogram"``; useful for tests and docs.
METRIC_TYPES: dict[str, str] = {
    **{name: "counter" for name in COUNTERS},
    **{name: "gauge" for name in GAUGES},
    **{name: "histogram" for name in HISTOGRAMS},
}

#: Value to use for the ``Content-Type`` header of the metrics endpoint.
PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

BUILD_INFO = "rvs_build_info"


@dataclass(frozen=True)
class _MetricDef:
    kind: str
    labels: tuple[str, ...]
    help_text: str


# HELP text is fixed on purpose: it is part of the observable contract, so a
# wording change is a (reviewed) contract change, not a side effect of a change
# elsewhere.
_DEFINITIONS: dict[str, _MetricDef] = {
    "rvs_http_requests_total": _MetricDef(
        "counter",
        COUNTERS["rvs_http_requests_total"],
        "HTTP requests by method, route and status.",
    ),
    "rvs_workers_spawned_total": _MetricDef(
        "counter", (), "Worker processes spawned since process start."
    ),
    "rvs_sessions_total": _MetricDef(
        "counter", (), "Chat sessions created since process start."
    ),
    "rvs_turns_total": _MetricDef("counter", ("result",), "Conversation turns by result."),
    "rvs_model_tokens_total": _MetricDef(
        "counter", ("layer", "kind"), "Model tokens by layer and kind."
    ),
    "rvs_model_requests_total": _MetricDef(
        "counter", ("layer", "model"), "Model requests by layer and model."
    ),
    "rvs_rate_limited_total": _MetricDef(
        "counter", ("zone",), "Requests rejected by rate limiting, by zone."
    ),
    "rvs_audit_events_total": _MetricDef(
        "counter", ("event", "outcome"), "Audit events written, by event and outcome."
    ),
    "rvs_http_in_flight_requests": _MetricDef(
        "gauge", (), "HTTP requests currently being served."
    ),
    "rvs_sse_streams_active": _MetricDef("gauge", (), "SSE streams currently open."),
    "rvs_workers_active": _MetricDef("gauge", (), "Worker processes currently alive."),
    "rvs_workers_capacity": _MetricDef("gauge", (), "Maximum worker processes allowed."),
    "rvs_sessions_active": _MetricDef("gauge", (), "Chat sessions not ended."),
    "rvs_handoff_tickets": _MetricDef(
        "gauge", ("status",), "Human handoff tickets by status."
    ),
    BUILD_INFO: _MetricDef(
        "gauge",
        GAUGES[BUILD_INFO],
        "Build and instance identity information; the value is always 1.",
    ),
    "rvs_http_request_duration_seconds": _MetricDef(
        "histogram",
        HISTOGRAMS["rvs_http_request_duration_seconds"],
        "HTTP request duration in seconds by method and route.",
    ),
    "rvs_turn_duration_seconds": _MetricDef(
        "histogram", ("result",), "Conversation turn duration in seconds by result."
    ),
}

# Label key: ``((label_name, label_value), ...)`` sorted by name.
_LabelKey = tuple[tuple[str, str], ...]


def _definition(name: str) -> _MetricDef:
    try:
        return _DEFINITIONS[name]
    except KeyError:
        raise KeyError(
            f"unknown metric {name!r}; only the C5-frozen names are allowed: "
            f"{', '.join(_DEFINITIONS)}"
        ) from None


def _coerce_number(value: Any, *, field: str = "value") -> int | float:
    # bool is an int subclass; accept it as 0/1 rather than rejecting a valid
    # "count" flag, but keep the type strict so strings never leak through.
    if isinstance(value, bool):
        return int(value)
    if not isinstance(value, (int, float)):
        raise TypeError(
            f"metric {field} must be int or float, got {type(value).__name__}"
        )
    return value


def _label_key(metric: str, labels: dict[str, Any]) -> _LabelKey:
    expected = _DEFINITIONS[metric].labels
    given = set(labels)
    expected_set = set(expected)
    if given != expected_set:
        missing = sorted(expected_set - given)
        unexpected = sorted(given - expected_set)
        raise TypeError(
            f"{metric} expects labels {list(expected)!r}; "
            f"missing={missing!r}, unexpected={unexpected!r}"
        )
    pairs: list[tuple[str, str]] = []
    for label in expected:
        value = labels[label]
        if value is None:
            raise TypeError(f"{metric} label {label!r} must not be None")
        pairs.append((label, value if isinstance(value, str) else str(value)))
    pairs.sort(key=lambda item: item[0])
    return tuple(pairs)


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _escape_help(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n")


def _format_number(value: int | float) -> str:
    if isinstance(value, int):
        return str(value)
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if value.is_integer():
        return str(int(value))
    return repr(value)


def _format_labels(label_key: _LabelKey, extra: tuple[str, str] | None = None) -> str:
    items = list(label_key)
    if extra is not None:
        items.append(extra)
    items.sort(key=lambda item: item[0])
    if not items:
        return ""
    body = ",".join(f'{name}="{_escape_label_value(value)}"' for name, value in items)
    return "{" + body + "}"


class MetricsRegistry:
    """Thread-safe, process-local registry for the frozen M3.2 metric set."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, dict[_LabelKey, int | float]] = {
            name: {} for name in COUNTERS
        }
        self._gauges: dict[str, dict[_LabelKey, int | float]] = {
            name: {} for name in GAUGES
        }
        self._histograms: dict[str, dict[_LabelKey, dict[str, Any]]] = {
            name: {} for name in HISTOGRAMS
        }
        # An unlabeled series exists from creation with the zero value, which is
        # what Prometheus clients do for unlabeled Counter/Gauge.
        for name, labels in COUNTERS.items():
            if not labels:
                self._counters[name][()] = 0
        for name, labels in GAUGES.items():
            if not labels:
                self._gauges[name][()] = 0
        for name, labels in HISTOGRAMS.items():
            if not labels:
                self._histograms[name][()] = self._empty_histogram()

    # ------------------------------------------------------------------
    # Mutations
    # ------------------------------------------------------------------
    def inc(self, name: str, value: int | float = 1, **labels: Any) -> None:
        """Add ``value`` to counter ``name``; labels must match the frozen set."""
        spec = _definition(name)
        if spec.kind != "counter":
            raise TypeError(f"{name} is a {spec.kind}, not a counter")
        amount = _coerce_number(value)
        if not math.isfinite(float(amount)):
            raise ValueError(f"{name} counter increment must be finite")
        if amount < 0:
            raise ValueError(f"{name} counter must not decrease")
        key = _label_key(name, labels)
        with self._lock:
            series = self._counters[name]
            series[key] = series.get(key, 0) + amount

    def set_gauge(self, name: str, value: int | float, **labels: Any) -> None:
        """Set gauge ``name`` to ``value``; labels must match the frozen set."""
        spec = _definition(name)
        if spec.kind != "gauge":
            raise TypeError(f"{name} is a {spec.kind}, not a gauge")
        numeric = _coerce_number(value)
        key = _label_key(name, labels)
        if name == BUILD_INFO:
            # The frozen contract says build info is always 1 and single-series.
            self._replace_build_info(key)
            return
        with self._lock:
            self._gauges[name][key] = numeric

    def observe(self, name: str, value: int | float, **labels: Any) -> None:
        """Record one histogram observation (seconds, finite, non-negative)."""
        spec = _definition(name)
        if spec.kind != "histogram":
            raise TypeError(f"{name} is a {spec.kind}, not a histogram")
        numeric = _coerce_number(value)
        if not math.isfinite(float(numeric)):
            raise ValueError(f"{name} observation must be finite")
        if numeric < 0:
            raise ValueError(f"{name} observation must be non-negative")
        key = _label_key(name, labels)
        with self._lock:
            series = self._histograms[name]
            entry = series.get(key)
            if entry is None:
                entry = self._empty_histogram()
                series[key] = entry
            entry["count"] += 1
            entry["sum"] += numeric
            buckets = entry["buckets"]
            for index, bound in enumerate(BUCKETS):
                if numeric <= bound:
                    buckets[index] += 1

    def set_build_info(
        self, instance_id: Any, artifact_id: Any, version: Any, git_sha: Any
    ) -> None:
        """Replace the single ``rvs_build_info`` series (value is always 1)."""
        key = _label_key(
            BUILD_INFO,
            {
                "instance_id": instance_id,
                "artifact_id": artifact_id,
                "version": version,
                "git_sha": git_sha,
            },
        )
        self._replace_build_info(key)

    def _replace_build_info(self, key: _LabelKey) -> None:
        with self._lock:
            series = self._gauges[BUILD_INFO]
            series.clear()
            series[key] = 1

    @staticmethod
    def _empty_histogram() -> dict[str, Any]:
        return {"buckets": [0] * len(BUCKETS), "sum": 0.0, "count": 0}

    # ------------------------------------------------------------------
    # Read-only views
    # ------------------------------------------------------------------
    def _copy_state(
        self,
    ) -> tuple[
        dict[str, dict[_LabelKey, int | float]],
        dict[str, dict[_LabelKey, int | float]],
        dict[str, dict[_LabelKey, dict[str, Any]]],
    ]:
        with self._lock:
            counters = {name: dict(series) for name, series in self._counters.items()}
            gauges = {name: dict(series) for name, series in self._gauges.items()}
            histograms = {
                name: {
                    key: {
                        "buckets": list(entry["buckets"]),
                        "sum": entry["sum"],
                        "count": entry["count"],
                    }
                    for key, entry in series.items()
                }
                for name, series in self._histograms.items()
            }
        return counters, gauges, histograms

    def render(self) -> str:
        """Render the registry in Prometheus text exposition format 0.0.4."""
        counters, gauges, histograms = self._copy_state()
        lines: list[str] = []
        for name, spec in _DEFINITIONS.items():
            lines.append(f"# HELP {name} {_escape_help(spec.help_text)}")
            lines.append(f"# TYPE {name} {spec.kind}")
            if spec.kind == "counter":
                for key, value in sorted(counters[name].items()):
                    lines.append(f"{name}{_format_labels(key)} {_format_number(value)}")
            elif spec.kind == "gauge":
                for key, value in sorted(gauges[name].items()):
                    lines.append(f"{name}{_format_labels(key)} {_format_number(value)}")
            else:
                for key, entry in sorted(histograms[name].items()):
                    for bound, count in zip(BUCKETS, entry["buckets"]):
                        lines.append(
                            f"{name}_bucket"
                            f"{_format_labels(key, extra=('le', _format_number(bound)))}"
                            f" {count}"
                        )
                    lines.append(
                        f"{name}_bucket"
                        f"{_format_labels(key, extra=('le', '+Inf'))}"
                        f" {entry['count']}"
                    )
                    lines.append(
                        f"{name}_sum{_format_labels(key)}"
                        f" {_format_number(entry['sum'])}"
                    )
                    lines.append(
                        f"{name}_count{_format_labels(key)} {entry['count']}"
                    )
        return "\n".join(lines) + "\n"

    def render_prometheus(self) -> str:
        """Alias for :meth:`render` (plan §3.2 spelling)."""
        return self.render()

    def snapshot(self) -> dict[str, Any]:
        """Return a plain, JSON-serialisable copy of the registry state."""
        counters, gauges, histograms = self._copy_state()
        snapshot_counters = {
            name: [
                {"labels": dict(key), "value": value}
                for key, value in sorted(series.items())
            ]
            for name, series in counters.items()
        }
        snapshot_gauges = {
            name: [
                {"labels": dict(key), "value": value}
                for key, value in sorted(series.items())
            ]
            for name, series in gauges.items()
        }
        snapshot_histograms = {
            name: [
                {
                    "labels": dict(key),
                    "count": entry["count"],
                    "sum": entry["sum"],
                    "buckets": {
                        **{
                            _format_number(bound): count
                            for bound, count in zip(BUCKETS, entry["buckets"])
                        },
                        "+Inf": entry["count"],
                    },
                }
                for key, entry in sorted(series.items())
            ]
            for name, series in histograms.items()
        }
        return {
            "counters": snapshot_counters,
            "gauges": snapshot_gauges,
            "histograms": snapshot_histograms,
        }


__all__ = [
    "BUCKETS",
    "COUNTERS",
    "GAUGES",
    "HISTOGRAMS",
    "METRIC_TYPES",
    "PROMETHEUS_CONTENT_TYPE",
    "MetricsRegistry",
]
