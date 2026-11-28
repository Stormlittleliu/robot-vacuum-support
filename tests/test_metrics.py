# -*- coding: utf-8 -*-
"""Tests for the frozen in-process metrics registry (M3.2 / C5).

The frozen vocabulary is restated here independently from the module so that a
silent rename / retype / label change in ``metrics.py`` fails this file, which is
the whole point of the C5 freeze: later stages (4.2 rate limiting, 4.3 auth) add
usage, never rename.
"""
from __future__ import annotations

import json
import re
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

from modules.instances.runtime.metrics import (  # noqa: E402
    BUCKETS,
    COUNTERS,
    GAUGES,
    HISTOGRAMS,
    METRIC_TYPES,
    PROMETHEUS_CONTENT_TYPE,
    MetricsRegistry,
)

EXPECTED_COUNTERS = {
    "rvs_http_requests_total": ("method", "route", "status"),
    "rvs_workers_spawned_total": (),
    "rvs_sessions_total": (),
    "rvs_turns_total": ("result",),
    "rvs_model_tokens_total": ("layer", "kind"),
    "rvs_model_requests_total": ("layer", "model"),
    "rvs_rate_limited_total": ("zone",),
    "rvs_audit_events_total": ("event", "outcome"),
}

EXPECTED_GAUGES = {
    "rvs_http_in_flight_requests": (),
    "rvs_sse_streams_active": (),
    "rvs_workers_active": (),
    "rvs_workers_capacity": (),
    "rvs_sessions_active": (),
    "rvs_handoff_tickets": ("status",),
    "rvs_build_info": ("instance_id", "artifact_id", "version", "git_sha"),
}

EXPECTED_HISTOGRAMS = {
    "rvs_http_request_duration_seconds": ("method", "route"),
    "rvs_turn_duration_seconds": ("result",),
}

EXPECTED_BUCKETS = (0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 30.0, 120.0)

_HELP_RE = re.compile(r"^# HELP (?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*) (?P<text>.*)$")
_TYPE_RE = re.compile(
    r"^# TYPE (?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*) "
    r"(?P<type>counter|gauge|histogram)$"
)
_SAMPLE_RE = re.compile(
    r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(?P<labels>.*)\})? (?P<value>\S+)$"
)
_LABEL_RE = re.compile(
    r'(?P<name>[a-zA-Z_][a-zA-Z0-9_]*)="(?P<value>(?:[^"\\]|\\.)*)"'
)

_UNESCAPE = {"\\": "\\", '"': '"', "n": "\n"}


def _unescape_label(raw: str) -> str:
    out: list[str] = []
    index = 0
    while index < len(raw):
        char = raw[index]
        if char != "\\":
            out.append(char)
            index += 1
            continue
        if index + 1 >= len(raw):
            pytest.fail(f"dangling backslash in label value {raw!r}")
        escaped = raw[index + 1]
        if escaped not in _UNESCAPE:
            pytest.fail(f"unsupported label escape \\{escaped} in {raw!r}")
        out.append(_UNESCAPE[escaped])
        index += 2
    return "".join(out)


def _parse_labels(raw: str) -> tuple[dict[str, str], list[str]]:
    labels: dict[str, str] = {}
    order: list[str] = []
    position = 0
    while position < len(raw):
        match = _LABEL_RE.match(raw, position)
        if match is None:
            pytest.fail(f"unparseable label list {raw!r} at offset {position}")
        name = match.group("name")
        if name in labels:
            pytest.fail(f"duplicate label {name!r} in {raw!r}")
        labels[name] = _unescape_label(match.group("value"))
        order.append(name)
        position = match.end()
        if position < len(raw):
            if raw[position] != ",":
                pytest.fail(f"expected ',' between labels in {raw!r}")
            position += 1
    return labels, order


def _number(raw: str) -> float:
    if raw == "NaN":
        return float("nan")
    if raw == "+Inf":
        return float("inf")
    if raw == "-Inf":
        return float("-inf")
    return float(raw)


def _parse(text: str):
    """Parse a Prometheus 0.0.4 exposition into (types, helps, samples)."""
    types: dict[str, str] = {}
    helps: dict[str, str] = {}
    samples: list[tuple[str, dict[str, str], str, list[str]]] = []
    for line in text.splitlines():
        if line.startswith("# HELP "):
            match = _HELP_RE.match(line)
            if match is None:
                pytest.fail(f"unparseable HELP line {line!r}")
            helps[match.group("name")] = match.group("text")
        elif line.startswith("# TYPE "):
            match = _TYPE_RE.match(line)
            if match is None:
                pytest.fail(f"unparseable TYPE line {line!r}")
            name = match.group("name")
            if name in types:
                pytest.fail(f"duplicate # TYPE for {name!r}")
            types[name] = match.group("type")
        elif line.startswith("#"):
            pytest.fail(f"unexpected comment line {line!r}")
        else:
            match = _SAMPLE_RE.match(line)
            if match is None:
                pytest.fail(f"unparseable sample line {line!r}")
            raw_labels = match.group("labels")
            labels, order = ({}, []) if raw_labels is None else _parse_labels(raw_labels)
            samples.append((match.group("name"), labels, match.group("value"), order))
    return types, helps, samples


def _key(name: str, **labels: str) -> tuple[str, tuple[tuple[str, str], ...]]:
    return name, tuple(sorted(labels.items()))


def _series(text: str) -> dict[tuple[str, tuple[tuple[str, str], ...]], float]:
    _, _, samples = _parse(text)
    series: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
    for name, labels, raw, _order in samples:
        key = (name, tuple(sorted(labels.items())))
        if key in series:
            pytest.fail(f"duplicate series {key!r}")
        series[key] = _number(raw)
    return series


def _family(sample_name: str, declared: set[str]) -> str | None:
    if sample_name in declared:
        return sample_name
    for suffix in ("_bucket", "_sum", "_count"):
        if sample_name.endswith(suffix):
            base = sample_name[: -len(suffix)]
            if base in declared:
                return base
    return None


# ----------------------------------------------------------------------
# Contract freeze
# ----------------------------------------------------------------------
def test_frozen_metric_names_types_and_buckets():
    assert COUNTERS == EXPECTED_COUNTERS
    assert GAUGES == EXPECTED_GAUGES
    assert HISTOGRAMS == EXPECTED_HISTOGRAMS
    expected_types = {
        **{name: "counter" for name in EXPECTED_COUNTERS},
        **{name: "gauge" for name in EXPECTED_GAUGES},
        **{name: "histogram" for name in EXPECTED_HISTOGRAMS},
    }
    assert METRIC_TYPES == expected_types
    assert BUCKETS == EXPECTED_BUCKETS
    assert isinstance(BUCKETS, tuple)
    assert PROMETHEUS_CONTENT_TYPE == "text/plain; version=0.0.4; charset=utf-8"


def test_every_frozen_metric_is_declared_in_render():
    text = MetricsRegistry().render()
    types, helps, _samples = _parse(text)
    assert set(types) == set(METRIC_TYPES)
    assert set(helps) == set(METRIC_TYPES)
    lines = text.splitlines()
    help_positions = {line.split()[2]: i for i, line in enumerate(lines) if line.startswith("# HELP ")}
    type_positions = {line.split()[2]: i for i, line in enumerate(lines) if line.startswith("# TYPE ")}
    for name, kind in METRIC_TYPES.items():
        assert types[name] == kind
        assert helps[name], f"{name} needs a non-empty stable HELP"
        assert help_positions[name] < type_positions[name]


# ----------------------------------------------------------------------
# Render format / values
# ----------------------------------------------------------------------
def test_counter_render_format_and_values():
    registry = MetricsRegistry()
    registry.inc(
        "rvs_http_requests_total", method="GET", route="/api/health", status="200"
    )
    registry.inc(
        "rvs_http_requests_total",
        value=2,
        method="GET",
        route="/api/health",
        status="200",
    )
    text = registry.render()
    assert (
        'rvs_http_requests_total{method="GET",route="/api/health",status="200"} 3'
        in text
    )
    assert 'rvs_http_requests_total{method="GET",route="/api/health",status="200"} 3.0' not in text
    series = _series(text)
    assert (
        series[
            _key(
                "rvs_http_requests_total",
                method="GET",
                route="/api/health",
                status="200",
            )
        ]
        == 3
    )
    # other label sets stay independent series
    registry.inc(
        "rvs_http_requests_total", method="POST", route="/api/chat", status="500"
    )
    lines = [
        line
        for line in registry.render().splitlines()
        if line.startswith("rvs_http_requests_total{")
    ]
    assert len(lines) == 2
    assert any('status="500"' in line and line.endswith(" 1") for line in lines)


def test_unlabeled_counter_renders_zero():
    series = _series(MetricsRegistry().render())
    assert series[_key("rvs_workers_spawned_total")] == 0
    assert series[_key("rvs_sessions_total")] == 0


def test_gauge_render_and_stable_number_formatting():
    registry = MetricsRegistry()
    registry.set_gauge("rvs_workers_capacity", 8)
    registry.set_gauge("rvs_sessions_active", 2.0)
    registry.set_gauge("rvs_http_in_flight_requests", 0.0123)
    registry.set_gauge("rvs_handoff_tickets", 2, status="waiting")
    text = registry.render()
    assert "rvs_workers_capacity 8\n" in text
    assert "rvs_sessions_active 2\n" in text
    assert "rvs_sessions_active 2.0\n" not in text
    assert "rvs_http_in_flight_requests 0.0123\n" in text
    assert 'rvs_handoff_tickets{status="waiting"} 2\n' in text
    series = _series(text)
    assert series[_key("rvs_workers_capacity")] == 8
    assert series[_key("rvs_sessions_active")] == 2
    assert series[_key("rvs_http_in_flight_requests")] == pytest.approx(0.0123)
    assert series[_key("rvs_handoff_tickets", status="waiting")] == 2


def test_label_order_is_sorted_and_values_are_escaped():
    registry = MetricsRegistry()
    method = 'GE"T'
    route = "/x\\y\nz"
    registry.inc(
        "rvs_http_requests_total", method=method, route=route, status=200
    )
    text = registry.render()
    expected_line = (
        r'rvs_http_requests_total{method="GE\"T",route="/x\\y\nz",status="200"} 1'
    )
    assert expected_line in text
    series = _series(text)
    assert (
        series[
            _key(
                "rvs_http_requests_total",
                method=method,
                route=route,
                status="200",
            )
        ]
        == 1
    )
    # an escaped newline never breaks the exposition into an extra sample line
    sample_lines = [
        line
        for line in text.splitlines()
        if line.startswith("rvs_http_requests_total{")
    ]
    assert len(sample_lines) == 1


def test_histogram_suffixes_boundaries_and_values():
    registry = MetricsRegistry()
    for value in (0.005, 0.006, 120.0, 120.5):
        registry.observe(
            "rvs_http_request_duration_seconds",
            value,
            method="GET",
            route="/api/x",
        )
    text = registry.render()
    series = _series(text)
    labels = {"method": "GET", "route": "/api/x"}

    def bucket(le: str) -> float:
        return series[
            _key("rvs_http_request_duration_seconds_bucket", le=le, **labels)
        ]

    # 0.005 is inclusive on the 0.005 bucket edge.
    assert bucket("0.005") == 1
    assert bucket("0.01") == 2
    assert bucket("0.05") == 2
    assert bucket("0.1") == 2
    assert bucket("0.5") == 2
    assert bucket("1") == 2
    assert bucket("5") == 2
    assert bucket("30") == 2
    assert bucket("120") == 3
    assert bucket("+Inf") == 4
    assert series[_key("rvs_http_request_duration_seconds_count", **labels)] == 4
    assert series[
        _key("rvs_http_request_duration_seconds_sum", **labels)
    ] == pytest.approx(240.511)

    assert (
        'rvs_http_request_duration_seconds_bucket{le="0.005",method="GET",route="/api/x"} 1'
        in text
    )
    assert 'le="120"' in text
    assert 'le="120.0"' not in text
    assert 'rvs_http_request_duration_seconds_bucket{le="+Inf",method="GET",route="/api/x"} 4' in text


def test_render_is_parseable_and_internally_consistent():
    registry = MetricsRegistry()
    registry.inc(
        "rvs_http_requests_total", method="GET", route="/api/health", status="200"
    )
    registry.observe(
        "rvs_http_request_duration_seconds", 0.123, method="GET", route="/api/health"
    )
    registry.set_gauge("rvs_workers_active", 1)
    registry.set_gauge("rvs_sse_streams_active", 2)
    first = registry.render()
    assert registry.render() == first  # deterministic
    assert first.endswith("\n")
    assert "\r" not in first

    types, helps, samples = _parse(first)
    assert set(types) == set(helps) == set(METRIC_TYPES)
    assert samples, "at least the unlabeled zero-valued series are present"

    declared = set(METRIC_TYPES)
    series = _series(first)
    for sample_name, labels, raw, order in samples:
        assert order == sorted(order), f"labels not sorted in {sample_name}"
        _number(raw)  # raises if the value is not a Prometheus float
        family = _family(sample_name, declared)
        assert family is not None, f"undeclared sample {sample_name}"
        if METRIC_TYPES[family] == "histogram":
            assert sample_name in {
                f"{family}_bucket",
                f"{family}_sum",
                f"{family}_count",
            }
        else:
            assert sample_name == family

    # every observed histogram exposes all buckets, _sum and _count
    hist_labels = {"method": "GET", "route": "/api/health"}
    for bound in BUCKETS:
        le = (
            str(int(bound))
            if float(bound).is_integer()
            else repr(float(bound))
        )
        assert _key(
            "rvs_http_request_duration_seconds_bucket", le=le, **hist_labels
        ) in series
    assert series[
        _key("rvs_http_request_duration_seconds_bucket", le="+Inf", **hist_labels)
    ] == series[_key("rvs_http_request_duration_seconds_count", **hist_labels)]
    assert series[_key("rvs_http_request_duration_seconds_count", **hist_labels)] == 1


def test_render_prometheus_alias_matches_render():
    registry = MetricsRegistry()
    registry.inc("rvs_turns_total", result="ok")
    assert registry.render_prometheus() == registry.render()
    assert "# TYPE rvs_turns_total counter" in registry.render_prometheus()


# ----------------------------------------------------------------------
# Build info
# ----------------------------------------------------------------------
def test_build_info_is_single_series_with_value_one():
    registry = MetricsRegistry()
    registry.set_build_info("inst-1", "artifact-1", "1.0.0", "abc123")
    text = registry.render()
    line = (
        'rvs_build_info{artifact_id="artifact-1",git_sha="abc123",'
        'instance_id="inst-1",version="1.0.0"} 1'
    )
    assert line in text
    assert text.count("\nrvs_build_info{") == 1

    registry.set_build_info("inst-2", "artifact-2", "1.0.1", "def456")
    replaced = registry.render()
    assert replaced.count("\nrvs_build_info{") == 1
    assert 'instance_id="inst-2"' in replaced
    assert 'instance_id="inst-1"' not in replaced

    # set_gauge on build info keeps the frozen value at 1 and replaces the set
    registry.set_gauge(
        "rvs_build_info",
        7,
        instance_id="inst-3",
        artifact_id="artifact-3",
        version="1.0.2",
        git_sha="0123abc",
    )
    series = _series(registry.render())
    assert (
        series[
            _key(
                "rvs_build_info",
                instance_id="inst-3",
                artifact_id="artifact-3",
                version="1.0.2",
                git_sha="0123abc",
            )
        ]
        == 1
    )


# ----------------------------------------------------------------------
# Snapshot
# ----------------------------------------------------------------------
def test_snapshot_is_plain_dict_with_expected_content():
    registry = MetricsRegistry()
    registry.inc("rvs_turns_total", result="ok")
    registry.inc("rvs_turns_total", value=2, result="error")
    registry.set_gauge("rvs_workers_active", 2)
    registry.set_build_info("inst-1", "artifact-1", "1.0.0", "abc123")
    registry.observe("rvs_turn_duration_seconds", 0.25, result="ok")

    snapshot = registry.snapshot()
    assert set(snapshot) == {"counters", "gauges", "histograms"}
    assert set(snapshot["counters"]) == set(EXPECTED_COUNTERS)
    assert set(snapshot["gauges"]) == set(EXPECTED_GAUGES)
    assert set(snapshot["histograms"]) == set(EXPECTED_HISTOGRAMS)

    assert snapshot["counters"]["rvs_turns_total"] == [
        {"labels": {"result": "error"}, "value": 2},
        {"labels": {"result": "ok"}, "value": 1},
    ]
    assert snapshot["counters"]["rvs_workers_spawned_total"] == [
        {"labels": {}, "value": 0}
    ]
    assert snapshot["counters"]["rvs_http_requests_total"] == []

    assert snapshot["gauges"]["rvs_workers_active"] == [{"labels": {}, "value": 2}]
    assert snapshot["gauges"]["rvs_build_info"] == [
        {
            "labels": {
                "instance_id": "inst-1",
                "artifact_id": "artifact-1",
                "version": "1.0.0",
                "git_sha": "abc123",
            },
            "value": 1,
        }
    ]

    histogram = snapshot["histograms"]["rvs_turn_duration_seconds"]
    assert len(histogram) == 1
    entry = histogram[0]
    assert entry["labels"] == {"result": "ok"}
    assert entry["count"] == 1
    assert entry["sum"] == pytest.approx(0.25)
    assert entry["buckets"] == {
        "0.005": 0,
        "0.01": 0,
        "0.05": 0,
        "0.1": 0,
        "0.5": 1,
        "1": 1,
        "5": 1,
        "30": 1,
        "120": 1,
        "+Inf": 1,
    }

    # plain dict -> JSON-serialisable (no custom objects / tuples as keys)
    assert json.loads(json.dumps(snapshot)) == snapshot


# ----------------------------------------------------------------------
# Error handling
# ----------------------------------------------------------------------
def test_unknown_metric_name_raises_key_error():
    registry = MetricsRegistry()
    with pytest.raises(KeyError):
        registry.inc("rvs_not_frozen_total")
    with pytest.raises(KeyError):
        registry.set_gauge("rvs_not_frozen_gauge", 1)
    with pytest.raises(KeyError):
        registry.observe("rvs_not_frozen_seconds", 1.0)


def test_wrong_type_and_label_mismatch_are_rejected():
    registry = MetricsRegistry()
    with pytest.raises(TypeError):
        registry.inc("rvs_workers_active")
    with pytest.raises(TypeError):
        registry.observe("rvs_turns_total", 0.1, result="ok")
    with pytest.raises(TypeError):
        registry.set_gauge("rvs_workers_spawned_total", 1)
    with pytest.raises(TypeError):
        registry.inc("rvs_turns_total")  # missing label
    with pytest.raises(TypeError):
        registry.inc("rvs_http_requests_total", method="GET")  # partial labels
    with pytest.raises(TypeError):
        registry.inc("rvs_turns_total", result="ok", extra="x")  # unknown label
    with pytest.raises(ValueError):
        registry.inc("rvs_workers_spawned_total", -1)
    with pytest.raises(ValueError):
        registry.observe("rvs_turn_duration_seconds", -0.1, result="ok")
    with pytest.raises(TypeError):
        registry.set_gauge("rvs_workers_active", "3")
    # rejected calls must not have mutated anything
    snapshot = registry.snapshot()
    assert snapshot["counters"]["rvs_workers_spawned_total"] == [
        {"labels": {}, "value": 0}
    ]
    assert snapshot["histograms"]["rvs_turn_duration_seconds"] == []


# ----------------------------------------------------------------------
# Concurrency
# ----------------------------------------------------------------------
def test_concurrent_updates_are_lossless():
    registry = MetricsRegistry()
    thread_count = 8
    per_thread = 1000

    def worker(index: int) -> None:
        for _ in range(per_thread):
            registry.inc("rvs_workers_spawned_total")
            registry.observe(
                "rvs_turn_duration_seconds", 0.25, result=f"r{index % 2}"
            )

    threads = [
        threading.Thread(target=worker, args=(index,)) for index in range(thread_count)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    series = _series(registry.render())
    assert series[_key("rvs_workers_spawned_total")] == thread_count * per_thread
    for result in ("r0", "r1"):
        labels = {"result": result}
        assert (
            series[_key("rvs_turn_duration_seconds_count", **labels)]
            == thread_count * per_thread // 2
        )
        assert series[
            _key("rvs_turn_duration_seconds_sum", **labels)
        ] == pytest.approx(thread_count * per_thread // 2 * 0.25)
