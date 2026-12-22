"""The typed Key-Metric facade + frozen instrument catalog (F38 §4).

``ScfMetrics`` is the ONLY way feature slices touch metrics: one typed method
per spec Key Metric, mapped onto the frozen Prometheus instrument catalog below
with **bounded label cardinality**. High-cardinality dimensions (task ids, run
ids, user ids, raw workspace ids) are rejected by construction — they are not
parameters of any facade method and the guard strips them if smuggled in.

Implementations:

- :class:`RecordingMetrics` — the in-process implementation. It keeps real
  counter/histogram/gauge values keyed by (bounded) label sets, is directly
  assertable in tests, and renders the Prometheus text exposition for the
  internal scrape endpoint. When the OpenTelemetry SDK dependency lands, this
  registry becomes the bridge's local mirror; the facade contract is unchanged.
- :class:`NoopMetrics` — the degraded mode (``OBS_ENABLED=false``): every method
  is a cheap no-op so producers call the facade unconditionally (spec AC18).

The process singleton is owned by :func:`get_metrics` / :func:`set_metrics`;
:func:`~scf_obs.telemetry.setup_telemetry` installs the right implementation.
"""

from __future__ import annotations

import itertools
import threading
from bisect import bisect_left
from collections.abc import Callable, Mapping
from typing import Protocol, runtime_checkable

__all__ = [
    "CARDINALITY_CAP",
    "FORBIDDEN_LABELS",
    "HISTOGRAM_BUCKETS",
    "INSTRUMENT_CATALOG",
    "RUN_OUTCOMES",
    "Instrument",
    "NoopMetrics",
    "RecordingMetrics",
    "ScfMetrics",
    "get_metrics",
    "render_prometheus",
    "reset_metrics",
    "set_metrics",
]

# --------------------------------------------------------------------------- #
# Frozen instrument catalog (spec §4) — names, kinds, and allowed label keys.  #
# --------------------------------------------------------------------------- #


class Instrument:
    """One catalog entry: Prometheus name, kind, and its bounded label keys."""

    __slots__ = ("kind", "labels", "name")

    def __init__(self, name: str, kind: str, labels: tuple[str, ...]) -> None:
        self.name = name
        self.kind = kind  # counter | histogram | gauge
        self.labels = labels


INSTRUMENT_CATALOG: dict[str, Instrument] = {
    i.name: i
    for i in (
        # --- Cost ---
        Instrument(
            "scf_model_tokens_total",
            "counter",
            ("service", "provider", "model", "phase", "token_kind"),
        ),
        Instrument(
            "scf_model_cost_usd_total", "counter", ("service", "provider", "model", "phase")
        ),
        Instrument("scf_cost_emit_failures_total", "counter", ("service", "reason")),
        Instrument("scf_unpriced_model_total", "counter", ("provider", "model")),
        # --- Workflow quality ---
        Instrument("scf_workflow_runs_total", "counter", ("workflow", "terminal_state")),
        Instrument("scf_approval_decisions_total", "counter", ("gate", "decision")),
        Instrument("scf_pr_outcomes_total", "counter", ("outcome",)),
        Instrument("scf_time_to_merge_seconds", "histogram", ()),
        Instrument("scf_task_duration_seconds", "histogram", ("workflow",)),
        Instrument("scf_spec_completeness", "histogram", ()),
        # --- Agent quality ---
        Instrument("scf_agent_runs_total", "counter", ("status", "skill_profile")),
        Instrument("scf_agent_retries_total", "counter", ("skill_profile",)),
        Instrument("scf_agent_confidence", "histogram", ("skill_profile",)),
        Instrument("scf_requirement_satisfaction_ratio", "histogram", ()),
        # --- Retrieval quality ---
        Instrument("scf_retrieval_requests_total", "counter", ("hit",)),
        Instrument("scf_retrieval_latency_seconds", "histogram", ("stage",)),
        Instrument("scf_reranker_delta", "histogram", ()),
        Instrument("scf_mcp_calls_total", "counter", ("connection", "status")),
        Instrument("scf_mcp_call_latency_seconds", "histogram", ("connection",)),
        Instrument("scf_mcp_freshness_lag_seconds", "gauge", ("connection",)),
        # --- Service levels and platform health, sampled by the API (#941) ---
        Instrument("scf_http_requests_total", "counter", ("code",)),
        Instrument("scf_runs_ended_total", "counter", ("outcome",)),
        Instrument("scf_run_start_delay_seconds", "histogram", ()),
        Instrument("scf_runs_open", "gauge", ("state",)),
        Instrument("scf_run_oldest_seconds", "gauge", ("state",)),
        Instrument("scf_task_queue_depth", "gauge", ()),
        Instrument("scf_workers", "gauge", ("kind",)),
        Instrument("scf_dependency_up", "gauge", ("dependency",)),
        Instrument("scf_database_connections_ratio", "gauge", ()),
        Instrument("scf_health_sampled_at_seconds", "gauge", ()),
        Instrument("scf_backup_ok", "gauge", ()),
        Instrument("scf_backup_due_timestamp_seconds", "gauge", ()),
    )
}

#: Label keys that must NEVER appear on a Prometheus series (spec AC11).
#: ``workspace_id`` is additionally allowed only behind OBS_METRIC_WORKSPACE_LABEL,
#: and even then it is not part of the frozen catalog above.
FORBIDDEN_LABELS: frozenset[str] = frozenset(
    {"task_id", "workflow_run_id", "user_id", "workspace_id", "agent_run_id", "step_id"}
)

#: Retrieval stages the catalog bounds ``stage`` to.
RETRIEVAL_STAGES: frozenset[str] = frozenset({"semantic", "keyword", "fusion", "rerank", "total"})

#: Upper bounds of every histogram's buckets: ratios, latencies and run times alike.
HISTOGRAM_BUCKETS = (
    0.01, 0.05, 0.1, 0.25, 0.5, 0.75, 0.9, 1, 2, 5, 10, 30,
    60, 120, 300, 600, 1800, 3600, 14400, 86400, 604800,
)  # fmt: skip

#: How a run may end; ``refused`` is a model's refusal, whatever status the run got.
RUN_OUTCOMES = ("succeeded", "failed", "escalated", "cancelled", "refused")

#: Hard per-label distinct-value cap: past this, new values bucket to "other".
CARDINALITY_CAP = 100

_OTHER = "other"


# --------------------------------------------------------------------------- #
# Facade protocol                                                              #
# --------------------------------------------------------------------------- #


@runtime_checkable
class ScfMetrics(Protocol):
    """One typed method per spec Key Metric family (frozen contract, F38 §4)."""

    # --- Cost (called only via the UsageMeter) ---
    def record_model_cost(
        self,
        *,
        provider: str,
        model: str,
        kind: str,
        phase: str | None,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float,
    ) -> None: ...

    def record_unpriced_model(self, *, provider: str, model: str) -> None: ...

    def record_cost_emit_failure(self, *, reason: str) -> None: ...

    # --- Workflow quality ---
    def record_workflow_terminal(
        self, *, workflow: str, terminal_state: str, duration_seconds: float
    ) -> None: ...

    def record_approval_decision(self, *, gate: str, decision: str) -> None: ...

    def record_pr_outcome(self, *, outcome: str, time_to_merge_seconds: float | None) -> None: ...

    def observe_spec_completeness(self, *, score: float) -> None: ...

    # --- Agent quality ---
    def record_agent_run(
        self, *, status: str, skill_profile: str, retries: int, confidence: float | None
    ) -> None: ...

    def observe_requirement_satisfaction(self, *, ratio: float) -> None: ...

    # --- Retrieval quality ---
    def record_retrieval(
        self,
        *,
        hit: bool,
        total_latency_seconds: float,
        stage_latencies: Mapping[str, float],
        reranker_delta: float | None,
    ) -> None: ...

    def record_mcp_call(self, *, connection: str, status: str, latency_seconds: float) -> None: ...

    def set_mcp_freshness_lag(self, *, connection: str, lag_seconds: float) -> None: ...

    # --- Service levels and platform health ---
    def record_http_request(self, *, code: str) -> None: ...

    def record_run_start(self, *, delay_seconds: float) -> None: ...

    def record_run_end(self, *, outcome: str) -> None: ...

    def set_health_gauge(self, name: str, value: float, **labels: str) -> None: ...


class NoopMetrics:
    """Degraded-mode facade: every recorder is a no-op (spec AC1/AC18).

    The protocol members are declared explicitly (``isinstance`` protocol checks
    use ``getattr_static`` and never see ``__getattr__``); the catch-all keeps
    forward-compat with facade methods added later.
    """

    def _noop(self, *_args: object, **_kwargs: object) -> None:
        return None

    record_model_cost = _noop
    record_unpriced_model = _noop
    record_cost_emit_failure = _noop
    record_workflow_terminal = _noop
    record_approval_decision = _noop
    record_pr_outcome = _noop
    observe_spec_completeness = _noop
    record_agent_run = _noop
    observe_requirement_satisfaction = _noop
    record_retrieval = _noop
    record_mcp_call = _noop
    set_mcp_freshness_lag = _noop
    record_http_request = _noop
    record_run_start = _noop
    record_run_end = _noop
    set_health_gauge = _noop

    def __getattr__(self, name: str) -> Callable[..., None]:
        # Uniform no-op surface for facade methods added later.
        if name.startswith(("record_", "observe_", "set_")):
            return self._noop
        raise AttributeError(name)


# --------------------------------------------------------------------------- #
# Recording implementation                                                     #
# --------------------------------------------------------------------------- #

LabelSet = tuple[tuple[str, str], ...]


class Histogram:
    """Counts per bucket and a sum: its size does not grow with what it observes."""

    __slots__ = ("buckets", "sum")

    def __init__(self) -> None:
        #: One count per :data:`HISTOGRAM_BUCKETS` bound, not cumulative, and one above them all.
        self.buckets = [0] * (len(HISTOGRAM_BUCKETS) + 1)
        self.sum = 0.0

    def observe(self, value: float) -> None:
        self.buckets[bisect_left(HISTOGRAM_BUCKETS, value)] += 1
        self.sum += value


class RecordingMetrics:
    """In-process ``ScfMetrics`` with real values + the cardinality guard.

    ``allowed_values`` optionally pins a label key to an allow-list; a value
    outside it is bucketed to ``"other"`` (spec AC11). Independently, every
    label key is capped at :data:`CARDINALITY_CAP` distinct values.
    """

    def __init__(
        self,
        *,
        service: str = "scf",
        allowed_values: Mapping[str, frozenset[str]] | None = None,
    ) -> None:
        self._service = service
        self._allowed = {k: frozenset(v) for k, v in (allowed_values or {}).items()}
        self._seen: dict[str, set[str]] = {}
        self._lock = threading.Lock()
        self.counters: dict[str, dict[LabelSet, float]] = {}
        self.histograms: dict[str, dict[LabelSet, Histogram]] = {}
        self.gauges: dict[str, dict[LabelSet, float]] = {}

    # ---- guard ------------------------------------------------------------ #

    def _bound(self, key: str, value: str) -> str:
        allowed = self._allowed.get(key)
        if allowed is not None and value not in allowed:
            return _OTHER
        seen = self._seen.setdefault(key, set())
        if value not in seen:
            if len(seen) >= CARDINALITY_CAP:
                return _OTHER
            seen.add(value)
        return value

    def _labels(self, instrument: Instrument, **labels: str | None) -> LabelSet:
        out: list[tuple[str, str]] = []
        for key in instrument.labels:
            if key == "service":
                out.append(("service", self._service))
                continue
            raw = labels.get(key)
            if key in FORBIDDEN_LABELS:  # defense in depth; catalog never lists these
                continue
            value = "" if raw is None else str(raw)
            out.append((key, self._bound(key, value)))
        return tuple(out)

    # ---- primitive sinks --------------------------------------------------- #

    def _inc(self, name: str, amount: float, **labels: str | None) -> None:
        instrument = INSTRUMENT_CATALOG[name]
        label_set = self._labels(instrument, **labels)
        with self._lock:
            series = self.counters.setdefault(name, {})
            series[label_set] = series.get(label_set, 0.0) + amount

    def _observe(self, name: str, value: float, **labels: str | None) -> None:
        instrument = INSTRUMENT_CATALOG[name]
        label_set = self._labels(instrument, **labels)
        with self._lock:
            self.histograms.setdefault(name, {}).setdefault(label_set, Histogram()).observe(value)

    def _set(self, name: str, value: float, **labels: str | None) -> None:
        instrument = INSTRUMENT_CATALOG[name]
        label_set = self._labels(instrument, **labels)
        with self._lock:
            self.gauges.setdefault(name, {})[label_set] = value

    # ---- test/scrape helpers ------------------------------------------------ #

    @staticmethod
    def _match(label_set: LabelSet, subset: Mapping[str, str]) -> bool:
        as_dict = dict(label_set)
        return all(as_dict.get(k) == v for k, v in subset.items())

    def counter_value(self, name: str, **labels: str) -> float:
        return sum(v for ls, v in self.counters.get(name, {}).items() if self._match(ls, labels))

    def histogram_totals(self, name: str, **labels: str) -> tuple[int, float]:
        """How many values ``name`` observed, and their sum."""
        found = [h for ls, h in self.histograms.get(name, {}).items() if self._match(ls, labels)]
        return sum(sum(h.buckets) for h in found), sum(h.sum for h in found)

    def gauge_value(self, name: str, **labels: str) -> float | None:
        for ls, value in self.gauges.get(name, {}).items():
            if self._match(ls, labels):
                return value
        return None

    def label_values(self, name: str, key: str) -> set[str]:
        """Distinct recorded values of ``key`` on instrument ``name``."""
        series: Mapping[LabelSet, object] = (
            self.counters.get(name) or self.histograms.get(name) or self.gauges.get(name) or {}
        )
        return {dict(ls)[key] for ls in series if key in dict(ls)}

    # ---- ScfMetrics facade ------------------------------------------------ #

    def record_model_cost(
        self,
        *,
        provider: str,
        model: str,
        kind: str,  # reserved; deliberately kept off labels to bound cardinality
        phase: str | None,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float,
    ) -> None:
        common = {"provider": provider, "model": model, "phase": phase or "unknown"}
        self._inc("scf_model_tokens_total", prompt_tokens, token_kind="prompt", **common)  # nosec B106  # a label value
        self._inc("scf_model_tokens_total", completion_tokens, token_kind="completion", **common)  # nosec B106  # a label value
        self._inc("scf_model_cost_usd_total", cost_usd, **common)

    def record_unpriced_model(self, *, provider: str, model: str) -> None:
        self._inc("scf_unpriced_model_total", 1, provider=provider, model=model)

    def record_cost_emit_failure(self, *, reason: str) -> None:
        self._inc("scf_cost_emit_failures_total", 1, reason=reason)

    def record_workflow_terminal(
        self, *, workflow: str, terminal_state: str, duration_seconds: float
    ) -> None:
        self._inc("scf_workflow_runs_total", 1, workflow=workflow, terminal_state=terminal_state)
        self._observe("scf_task_duration_seconds", duration_seconds, workflow=workflow)

    def record_approval_decision(self, *, gate: str, decision: str) -> None:
        self._inc("scf_approval_decisions_total", 1, gate=gate, decision=decision)

    def record_pr_outcome(self, *, outcome: str, time_to_merge_seconds: float | None) -> None:
        self._inc("scf_pr_outcomes_total", 1, outcome=outcome)
        if time_to_merge_seconds is not None:
            self._observe("scf_time_to_merge_seconds", time_to_merge_seconds)

    def observe_spec_completeness(self, *, score: float) -> None:
        self._observe("scf_spec_completeness", score)

    def record_agent_run(
        self, *, status: str, skill_profile: str, retries: int, confidence: float | None
    ) -> None:
        self._inc("scf_agent_runs_total", 1, status=status, skill_profile=skill_profile)
        if retries:
            self._inc("scf_agent_retries_total", retries, skill_profile=skill_profile)
        if confidence is not None:
            self._observe("scf_agent_confidence", confidence, skill_profile=skill_profile)

    def observe_requirement_satisfaction(self, *, ratio: float) -> None:
        self._observe("scf_requirement_satisfaction_ratio", ratio)

    def record_retrieval(
        self,
        *,
        hit: bool,
        total_latency_seconds: float,
        stage_latencies: Mapping[str, float],
        reranker_delta: float | None,
    ) -> None:
        self._inc("scf_retrieval_requests_total", 1, hit="true" if hit else "false")
        self._observe("scf_retrieval_latency_seconds", total_latency_seconds, stage="total")
        for stage, latency in stage_latencies.items():
            bounded = stage if stage in RETRIEVAL_STAGES else _OTHER
            self._observe("scf_retrieval_latency_seconds", latency, stage=bounded)
        if reranker_delta is not None:
            self._observe("scf_reranker_delta", reranker_delta)

    def record_mcp_call(self, *, connection: str, status: str, latency_seconds: float) -> None:
        self._inc("scf_mcp_calls_total", 1, connection=connection, status=status)
        self._observe("scf_mcp_call_latency_seconds", latency_seconds, connection=connection)

    def set_mcp_freshness_lag(self, *, connection: str, lag_seconds: float) -> None:
        self._set("scf_mcp_freshness_lag_seconds", lag_seconds, connection=connection)

    def record_http_request(self, *, code: str) -> None:
        self._inc("scf_http_requests_total", 1, code=code)

    def start_at_zero(self, name: str, **labels: str) -> None:
        """Show a counter or histogram at zero: Prometheus sees no increase in a first value."""
        instrument = INSTRUMENT_CATALOG[name]
        if instrument.kind == "counter":
            self._inc(name, 0, **labels)
            return
        label_set = self._labels(instrument, **labels)
        with self._lock:
            self.histograms.setdefault(name, {}).setdefault(label_set, Histogram())

    def start_run_counters(self) -> None:
        for outcome in RUN_OUTCOMES:
            self.start_at_zero("scf_runs_ended_total", outcome=outcome)
        self.start_at_zero("scf_run_start_delay_seconds")

    def record_run_start(self, *, delay_seconds: float) -> None:
        self._observe("scf_run_start_delay_seconds", max(delay_seconds, 0.0))

    def record_run_end(self, *, outcome: str) -> None:
        self._inc("scf_runs_ended_total", 1, outcome=outcome)

    def set_health_gauge(self, name: str, value: float, **labels: str) -> None:
        self._set(name, value, **labels)


# --------------------------------------------------------------------------- #
# Prometheus text exposition (internal scrape endpoint)                        #
# --------------------------------------------------------------------------- #


def _fmt_labels(label_set: LabelSet) -> str:
    if not label_set:
        return ""
    # One unescaped value would fail the whole scrape.
    escapes = str.maketrans({"\\": r"\\", '"': r"\"", "\n": r"\n"})
    inner = ",".join(f'{k}="{v.translate(escapes)}"' for k, v in label_set)
    return "{" + inner + "}"


def render_prometheus(metrics: RecordingMetrics) -> str:
    """Render the recorded registry in the Prometheus text exposition format."""
    lines: list[str] = []
    for name, series in sorted(metrics.counters.items()):
        lines.append(f"# TYPE {name} counter")
        for label_set, value in sorted(series.items()):
            lines.append(f"{name}{_fmt_labels(label_set)} {value}")
    for name, series in sorted(metrics.gauges.items()):
        lines.append(f"# TYPE {name} gauge")
        for label_set, value in sorted(series.items()):
            lines.append(f"{name}{_fmt_labels(label_set)} {value}")
    for name, hseries in sorted(metrics.histograms.items()):
        lines.append(f"# TYPE {name} histogram")
        for label_set, histogram in sorted(hseries.items(), key=lambda item: item[0]):
            count_labels = tuple(sorted(label_set))
            cumulative = list(itertools.accumulate(histogram.buckets))
            bounds = [*(f"{bound:g}" for bound in HISTOGRAM_BUCKETS), "+Inf"]
            for bound, count in zip(bounds, cumulative, strict=True):
                le = (*count_labels, ("le", bound))
                lines.append(f"{name}_bucket{_fmt_labels(le)} {count}")
            lines.append(f"{name}_count{_fmt_labels(count_labels)} {cumulative[-1]}")
            lines.append(f"{name}_sum{_fmt_labels(count_labels)} {histogram.sum}")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# Process singleton                                                            #
# --------------------------------------------------------------------------- #

_metrics_lock = threading.Lock()
_metrics: ScfMetrics = NoopMetrics()


def get_metrics() -> ScfMetrics:
    """Return the process metrics facade (real or no-op; never raises)."""
    return _metrics


def set_metrics(metrics: ScfMetrics) -> ScfMetrics:
    """Install ``metrics`` as the process singleton and return it."""
    global _metrics
    with _metrics_lock:
        _metrics = metrics
    return metrics


def reset_metrics() -> None:
    """Reset the singleton to the no-op facade (test isolation)."""
    set_metrics(NoopMetrics())
