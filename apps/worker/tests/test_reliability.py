"""HARD-11: worker reliability primitives (hermetic, no broker).

Covers the ``ScfTask`` base (acks_late + autoretry + SETNX dedup), the
``configure_reliability`` Celery knobs, and the env-driven settings — the
reliability half of the worker coverage gate.
"""

from __future__ import annotations

import pytest
from celery import Celery
from celery.exceptions import SoftTimeLimitExceeded

import scf_worker.reliability as reliability
from scf_agent.providers.base import _within_task_limit
from scf_agent.providers.config import ModelClientConfig, ProviderName
from scf_contracts import env as scf_env
from scf_worker.agent_runner import run_agent_task
from scf_worker.indexer import index_source_task
from scf_worker.reliability import (
    InMemoryDedupBackend,
    RedisDedupBackend,
    ScfTask,
    TransientError,
    WorkerReliabilitySettings,
    configure_reliability,
    resolve_dedup_backend,
    set_dedup_backend,
    transient_errors,
)
from scf_worker.syncer import sync_source_task


@pytest.fixture(autouse=True)
def _fresh_dedup_backend() -> None:
    """Isolate each test with a fresh in-process dedup backend."""
    set_dedup_backend(InMemoryDedupBackend())
    yield
    set_dedup_backend(None)


# --------------------------------------------------------------------------- #
# WorkerReliabilitySettings / configure_reliability                            #
# --------------------------------------------------------------------------- #


def test_settings_from_env_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in [
        "SCF_WORKER_PREFETCH_MULTIPLIER",
        "SCF_WORKER_MAX_TASKS_PER_CHILD",
        "SCF_TASK_SOFT_TIME_LIMIT",
        "SCF_TASK_TIME_LIMIT",
        "SCF_TASK_MAX_RETRIES",
        "SCF_TASK_RETRY_BACKOFF",
        "SCF_TASK_ACKS_LATE",
    ]:
        monkeypatch.delenv(var, raising=False)
    cfg = WorkerReliabilitySettings.from_env()
    assert cfg.prefetch_multiplier == 1
    assert cfg.max_tasks_per_child == 200
    assert cfg.task_soft_time_limit == 300
    assert cfg.task_time_limit == 360
    assert cfg.max_retries == 3
    assert cfg.retry_backoff is True
    assert cfg.acks_late is True


def test_settings_from_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCF_WORKER_PREFETCH_MULTIPLIER", "4")
    monkeypatch.setenv("SCF_WORKER_MAX_TASKS_PER_CHILD", "50")
    monkeypatch.setenv("SCF_TASK_SOFT_TIME_LIMIT", "10")
    monkeypatch.setenv("SCF_TASK_TIME_LIMIT", "20")
    monkeypatch.setenv("SCF_TASK_MAX_RETRIES", "7")
    monkeypatch.setenv("SCF_TASK_RETRY_BACKOFF", "false")
    monkeypatch.setenv("SCF_TASK_ACKS_LATE", "no")
    cfg = WorkerReliabilitySettings.from_env()
    assert cfg.prefetch_multiplier == 4
    assert cfg.max_tasks_per_child == 50
    assert cfg.task_soft_time_limit == 10
    assert cfg.task_time_limit == 20
    assert cfg.max_retries == 7
    assert cfg.retry_backoff is False
    assert cfg.acks_late is False


def test_settings_from_env_bad_int_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCF_TASK_MAX_RETRIES", "not-a-number")
    monkeypatch.setenv("SCF_TASK_SOFT_TIME_LIMIT", "")
    cfg = WorkerReliabilitySettings.from_env()
    assert cfg.max_retries == 3
    assert cfg.task_soft_time_limit == 300


_PROVIDER_ENV = (
    "SCF_MODEL_PROVIDER",
    "SCF_LOCAL_CLI_ENABLED",
    "SCF_CLI_BRIDGE_URL",
    "SCF_LOCAL_CLI_TIMEOUT_S",
    "SCF_MODEL_TIMEOUT_S",
    "SCF_TASK_SOFT_TIME_LIMIT",
    "SCF_TASK_TIME_LIMIT",
    "SCF_AGENT_RUN_SOFT_TIME_LIMIT",
    "SCF_AGENT_RUN_TIME_LIMIT",
)


@pytest.fixture
def no_provider_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in scf_env.aliases(_PROVIDER_ENV):  # the old-prefix fallbacks too
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_an_agent_run_gets_the_task_limits_with_an_api_provider(
    no_provider_env: pytest.MonkeyPatch,
) -> None:
    no_provider_env.setenv("SCF_MODEL_PROVIDER", "anthropic")
    no_provider_env.setenv("ANTHROPIC_API_KEY", "test-key")
    no_provider_env.setenv("SCF_TASK_SOFT_TIME_LIMIT", "400")
    cfg = WorkerReliabilitySettings.from_env()
    assert (cfg.agent_run_soft_time_limit, cfg.agent_run_time_limit) == (400, 460)


def test_an_agent_run_gets_longer_with_the_local_cli_provider(
    no_provider_env: pytest.MonkeyPatch,
) -> None:
    """#635: 300 s fits about six local-CLI calls; the other tasks keep theirs."""
    no_provider_env.setenv("SCF_MODEL_PROVIDER", "local_cli")
    no_provider_env.setenv("SCF_CLI_BRIDGE_URL", "http://bridge:8099")
    cfg = WorkerReliabilitySettings.from_env()
    assert (cfg.task_soft_time_limit, cfg.task_time_limit) == (300, 360)
    assert cfg.agent_run_soft_time_limit == reliability.LOCAL_CLI_AGENT_RUN_SOFT_TIME_LIMIT
    assert cfg.agent_run_time_limit == cfg.agent_run_soft_time_limit + 60


def test_the_agent_run_limits_can_be_set(no_provider_env: pytest.MonkeyPatch) -> None:
    no_provider_env.setenv("SCF_MODEL_PROVIDER", "local_cli")
    no_provider_env.setenv("SCF_CLI_BRIDGE_URL", "http://bridge:8099")
    no_provider_env.setenv("SCF_AGENT_RUN_SOFT_TIME_LIMIT", "5000")
    no_provider_env.setenv("SCF_AGENT_RUN_TIME_LIMIT", "5400")
    cfg = WorkerReliabilitySettings.from_env()
    assert (cfg.agent_run_soft_time_limit, cfg.agent_run_time_limit) == (5000, 5400)


@pytest.mark.parametrize(
    ("provider", "timeout_s", "expected"),
    [
        ("anthropic", 600.0, 90.0),  # three attempts inside 90% of 300 s
        ("anthropic", 20.0, 20.0),  # a shorter one stays
        ("local_cli", 600.0, 270.0),  # never retried
    ],
)
def test_a_model_call_times_out_before_its_task_does(
    provider: str, timeout_s: float, expected: float
) -> None:
    config = ModelClientConfig(
        provider=ProviderName(provider), model="m", timeout_s=timeout_s, cli_name="claude"
    )
    app = Celery("model-timeout", broker="memory://", backend="cache+memory://")

    @app.task(soft_time_limit=300)
    def timeout_in_task() -> float:
        return _within_task_limit(config).timeout_s

    assert timeout_in_task.apply().get() == pytest.approx(expected)
    # Outside a task nothing stops a slow call: the API and the Temporal worker.
    assert timeout_in_task() == timeout_s
    assert _within_task_limit(config).timeout_s == timeout_s


def test_the_visibility_timeout_stays_above_the_agent_run_hard_limit() -> None:
    """acks_late + a visibility timeout under the hard limit would redeliver a live run."""
    app = Celery("t")
    configure_reliability(app, WorkerReliabilitySettings())
    assert app.conf.broker_transport_options["visibility_timeout"] == 3600
    app = Celery("t")
    configure_reliability(
        app, WorkerReliabilitySettings(agent_run_soft_time_limit=7200, agent_run_time_limit=7260)
    )
    assert app.conf.broker_transport_options["visibility_timeout"] == 7560


def test_the_visibility_timeout_fits_every_task_with_its_own_limit() -> None:
    """A long knowledge sync must not be delivered twice either (#635)."""
    app = Celery("t")
    configure_reliability(app, WorkerReliabilitySettings())

    @app.task(time_limit=3900)
    def long_sync() -> None: ...

    @app.task
    def short() -> None: ...

    @app.task(time_limit=16_000, acks_late=False)
    def recording() -> None: ...  # never delivered again, so nothing waits for it (#785)

    assert reliability.fit_visibility_timeout(app) == 4200
    assert app.conf.broker_transport_options["visibility_timeout"] == 4200


def test_the_worker_fits_the_visibility_timeout_to_its_tasks_when_it_starts() -> None:
    from celery.signals import celeryd_init

    from scf_worker.celery_app import celery_app

    before = dict(celery_app.conf.broker_transport_options)
    try:
        celeryd_init.send(sender="worker@test", instance=None, conf=celery_app.conf)
        timeout = celery_app.conf.broker_transport_options["visibility_timeout"]
    finally:
        celery_app.conf.broker_transport_options = before
    assert timeout >= sync_source_task.time_limit + 300
    assert timeout >= run_agent_task.time_limit + 300


def test_the_agent_run_task_carries_its_own_limits() -> None:
    from scf_worker.celery_app import RELIABILITY

    assert run_agent_task.soft_time_limit == RELIABILITY.agent_run_soft_time_limit
    assert run_agent_task.time_limit == RELIABILITY.agent_run_time_limit


def test_configure_reliability_applies_celery_knobs() -> None:
    app = Celery("t")
    cfg = configure_reliability(
        app,
        WorkerReliabilitySettings(
            prefetch_multiplier=2,
            max_tasks_per_child=99,
            task_soft_time_limit=11,
            task_time_limit=22,
            acks_late=True,
            reject_on_worker_lost=True,
        ),
    )
    assert app.conf.worker_prefetch_multiplier == 2
    assert app.conf.worker_max_tasks_per_child == 99
    assert app.conf.task_soft_time_limit == 11
    assert app.conf.task_time_limit == 22
    assert app.conf.task_acks_late is True
    assert app.conf.task_reject_on_worker_lost is True
    assert cfg.prefetch_multiplier == 2


def test_configure_reliability_reads_env_when_no_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCF_WORKER_PREFETCH_MULTIPLIER", "3")
    app = Celery("t2")
    configure_reliability(app)
    assert app.conf.worker_prefetch_multiplier == 3


# --------------------------------------------------------------------------- #
# ScfTask base config                                                        #
# --------------------------------------------------------------------------- #


def test_scftask_reliability_attributes() -> None:
    assert ScfTask.acks_late is True
    assert ScfTask.reject_on_worker_lost is True
    assert TransientError in ScfTask.autoretry_for
    assert ScfTask.retry_backoff is True
    assert ScfTask.retry_jitter is True


def test_scftask_autoretries_transient_error_in_eager_mode() -> None:
    app = Celery("retry-eager")
    app.conf.task_always_eager = True
    app.conf.task_eager_propagates = False
    calls = {"n": 0}

    @app.task(bind=True, base=ScfTask, max_retries=2, default_retry_delay=0)
    def flaky(self: ScfTask) -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise TransientError("blip")
        return "ok"

    result = flaky.apply()
    # Two TransientError raises, third attempt succeeds -> 3 invocations total.
    assert calls["n"] == 3
    assert result.result == "ok"


def test_scftask_does_not_retry_deterministic_error() -> None:
    app = Celery("deterministic")
    app.conf.task_always_eager = True
    app.conf.task_eager_propagates = False
    calls = {"n": 0}

    @app.task(bind=True, base=ScfTask, max_retries=3, default_retry_delay=0)
    def boom(self: ScfTask) -> str:
        calls["n"] += 1
        raise ValueError("deterministic")

    result = boom.apply()
    assert calls["n"] == 1  # not retried
    assert result.failed()


# --------------------------------------------------------------------------- #
# Dedup guard (is_duplicate / backends)                                        #
# --------------------------------------------------------------------------- #


def test_is_duplicate_first_then_replay() -> None:
    task = run_agent_task  # bound, so it has a request
    assert task.is_duplicate("key-1") is False  # first sight claims the slot
    assert task.is_duplicate("key-1") is True  # replay is a duplicate
    assert task.is_duplicate("key-2") is False  # different key is independent


def test_is_duplicate_ignores_empty_key() -> None:
    task = run_agent_task  # bound, so it has a request
    assert task.is_duplicate(None) is False
    assert task.is_duplicate("") is False
    # Repeated None never collapses (idempotency is opt-in).
    assert task.is_duplicate(None) is False


def test_dedup_key_is_namespaced_by_task_name() -> None:
    task = ScfTask()
    task.name = "scf.agent.run"
    assert task.dedup_key("abc") == "forge:task:dedup:scf.agent.run:abc"


def test_redis_dedup_backend_setnx_semantics() -> None:
    class FakeRedis:
        def __init__(self) -> None:
            self.store: dict[str, str] = {}

        def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None):
            if nx and key in self.store:
                return None
            self.store[key] = value
            return True

        def delete(self, key: str) -> None:
            del self.store[key]

    backend = RedisDedupBackend(FakeRedis())
    assert backend.seen("k", ttl_s=60) is False
    assert backend.seen("k", ttl_s=60) is True
    backend.hold("k", ttl_s=60)
    assert backend.seen("k", ttl_s=60) is True
    backend.release("k")
    assert backend.seen("k", ttl_s=60) is False


def test_in_memory_dedup_ttl_eviction() -> None:
    backend = InMemoryDedupBackend()
    assert backend.seen("k", ttl_s=1) is False
    assert backend.seen("k", ttl_s=1) is True
    # Force expiry by shrinking the stored ttl via a re-key under a past window.
    backend._seen["k"] = 0.0  # simulate expired entry
    assert backend.seen("k", ttl_s=1) is False


def test_resolve_dedup_backend_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    set_dedup_backend(None)
    monkeypatch.setenv("SCF_TASK_DEDUP_BACKEND", "memory")
    backend = resolve_dedup_backend()
    assert isinstance(backend, InMemoryDedupBackend)
    # Cached: a second resolve returns the same instance.
    assert resolve_dedup_backend() is backend


def test_build_dedup_backend_redis_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCF_TASK_DEDUP_BACKEND", raising=False)

    class _FakeRedisModule:
        class Redis:
            @staticmethod
            def from_url(url: str) -> object:
                return object()

    monkeypatch.setitem(__import__("sys").modules, "redis", _FakeRedisModule)
    backend = reliability._build_dedup_backend()
    assert isinstance(backend, RedisDedupBackend)


def test_build_dedup_backend_falls_back_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCF_TASK_DEDUP_BACKEND", raising=False)

    class _BoomModule:
        class Redis:
            @staticmethod
            def from_url(url: str) -> object:
                raise RuntimeError("no redis")

    monkeypatch.setitem(__import__("sys").modules, "redis", _BoomModule)
    backend = reliability._build_dedup_backend()
    assert isinstance(backend, InMemoryDedupBackend)


def test_transient_errors_introspection() -> None:
    assert TransientError in tuple(transient_errors())


# --------------------------------------------------------------------------- #
# Task-level enqueue dedup (agent / index / sync)                              #
# --------------------------------------------------------------------------- #


def test_run_agent_task_dedups_re_enqueue() -> None:
    task_id = "00000000-0000-0000-0000-0000000000c3"
    objective = {"objective": "do the thing", "task_id": task_id}
    first = run_agent_task(objective)
    assert first.get("deduplicated") is not True
    second = run_agent_task(objective)
    assert second == {"deduplicated": True, "idempotency_key": task_id}


def test_run_agent_task_explicit_idempotency_key() -> None:
    objective = {"objective": "x"}
    run_agent_task(objective, idempotency_key="IDEM-9")
    dup = run_agent_task(objective, idempotency_key="IDEM-9")
    assert dup == {"deduplicated": True, "idempotency_key": "IDEM-9"}


def test_run_agent_task_soft_time_limit_escalates(monkeypatch: pytest.MonkeyPatch) -> None:
    import scf_worker.agent_runner as ar

    def _raise(*_a, **_k):
        raise SoftTimeLimitExceeded

    monkeypatch.setattr(ar, "run_objective", _raise)
    out = run_agent_task({"objective": "runaway"}, idempotency_key="T-slow")
    assert out["escalated"] is True
    assert out["reason"] == "soft_time_limit_exceeded"


def test_index_source_task_dedups_re_enqueue(monkeypatch: pytest.MonkeyPatch) -> None:
    import scf_worker.indexer as idx

    def _build_boom():  # pragma: no cover - must not be reached on a duplicate
        raise AssertionError("build_knowledge_service must not run on a duplicate")

    monkeypatch.setattr(idx, "build_knowledge_service", _build_boom)
    # Pre-claim the idempotency slot (as a prior delivery would), then assert the
    # re-delivered enqueue short-circuits before building the service.
    assert index_source_task.is_duplicate("K") is False
    dup = index_source_task("s1", {"a.md": "x"}, idempotency_key="K")
    assert dup == {"deduplicated": True, "idempotency_key": "K"}


def test_sync_source_task_dedups_re_enqueue(monkeypatch: pytest.MonkeyPatch) -> None:
    import scf_worker.syncer as syncer

    def _build_boom():  # pragma: no cover - must not run on a duplicate
        raise AssertionError("build_knowledge_service must not run on a duplicate")

    monkeypatch.setattr(syncer, "build_knowledge_service", _build_boom)
    dup_key = "SYNC-1"
    assert sync_source_task.is_duplicate(dup_key) is False  # pre-claim
    dup = sync_source_task("s1", files={"a.md": "x"}, idempotency_key=dup_key)
    assert dup == {"deduplicated": True, "idempotency_key": dup_key}
