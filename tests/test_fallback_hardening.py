"""Regression tests for the hardened fallback and circuit breaker."""
import threading

import pytest

from app.fallback import (
    CircuitBreaker,
    CircuitState,
    FallbackChain,
    ModelConfig,
    SQLiteBackend,
)


def test_half_open_admits_only_one_concurrent_probe():
    breaker = CircuitBreaker("probe", fail_max=1, reset_timeout=0)
    breaker.record_failure()
    assert breaker.state == CircuitState.HALF_OPEN

    results = []
    barrier = threading.Barrier(12)

    def attempt():
        barrier.wait()
        results.append(breaker.allow_request())

    threads = [threading.Thread(target=attempt) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=3)

    assert all(not thread.is_alive() for thread in threads)
    assert results.count(True) == 1
    assert results.count(False) == 11


def test_half_open_probe_can_be_released_after_neutral_error():
    breaker = CircuitBreaker("neutral", fail_max=1, reset_timeout=0)
    breaker.record_failure()
    assert breaker.allow_request()
    assert not breaker.allow_request()

    breaker.release_probe()
    assert breaker.allow_request()


def test_expired_half_open_probe_lease_is_reclaimed():
    breaker = CircuitBreaker(
        "lease", fail_max=1, reset_timeout=0, probe_lease_timeout=0.01
    )
    breaker.record_failure()
    assert breaker.allow_request()
    import time
    time.sleep(0.02)
    assert breaker.allow_request()


def test_sqlite_reads_legacy_state_without_probe_fields(tmp_path):
    import json
    import sqlite3

    path = str(tmp_path / "legacy.sqlite3")
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE circuit (provider TEXT PRIMARY KEY, data TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO circuit VALUES (?, ?)",
            ("legacy", json.dumps({
                "state": "closed", "opened_at": 0.0, "successes": 0, "failures": []
            })),
        )
    breaker = CircuitBreaker("legacy", backend=SQLiteBackend(path))
    assert breaker.allow_request()


def test_each_model_receives_its_own_unmodified_message_copy():
    original = [
        {"role": "system", "content": "system"},
        *[{"role": "user", "content": str(i)} for i in range(10)],
    ]
    seen = []

    def too_long(messages, **kwargs):
        seen.append(messages)
        raise Exception("maximum context length exceeded")

    def succeed(messages, **kwargs):
        seen.append(messages)
        return "ok"

    chain = FallbackChain(
        [
            ModelConfig("first", "p1", too_long, max_retries=0),
            ModelConfig("second", "p2", succeed, max_retries=0),
        ],
        {},
    )
    result = chain.call(original)

    assert result["model"] == "second"
    # The first call sees the original context; its retry sees a truncated copy.
    # The next provider must receive the untouched original context.
    assert seen[0] == original
    assert len(seen[1]) < len(original)
    assert seen[2] == original
    assert len(original) == 11


def test_attempts_counts_calls_across_the_whole_chain():
    calls = []

    def fail(messages, **kwargs):
        calls.append("fail")
        error = Exception("503")
        error.status_code = 503
        raise error

    def succeed(messages, **kwargs):
        calls.append("ok")
        return "done"

    chain = FallbackChain(
        [
            ModelConfig("first", "p1", fail, max_retries=1, base_delay=0),
            ModelConfig("second", "p2", succeed, max_retries=0),
        ],
        {},
    )
    result = chain.call([{"role": "user", "content": "hi"}])

    assert calls == ["fail", "fail", "ok"]
    assert result["attempts"] == 3


def test_non_string_provider_response_uses_fallback():
    def invalid(messages, **kwargs):
        return None

    def valid(messages, **kwargs):
        return "valid"

    chain = FallbackChain(
        [
            ModelConfig("invalid", "p1", invalid, max_retries=0),
            ModelConfig("valid", "p2", valid, max_retries=0),
        ],
        {},
    )
    assert chain.call([{"role": "user", "content": "hi"}])["content"] == "valid"


def test_invalid_chain_and_model_configuration_rejected():
    with pytest.raises(ValueError):
        FallbackChain([], {})
    with pytest.raises(ValueError):
        ModelConfig("m", "p", lambda *_: "ok", max_retries=-1)
    with pytest.raises(ValueError):
        CircuitBreaker("p", fail_max=0)


def test_overall_timeout_stops_before_another_attempt():
    import time

    calls = []

    def slow_failure(messages, **kwargs):
        calls.append(1)
        error = Exception("503")
        error.status_code = 503
        raise error

    chain = FallbackChain(
        [ModelConfig("m", "p", slow_failure, max_retries=10, base_delay=0.1)],
        {},
        overall_timeout=0.01,
    )
    with pytest.raises(RuntimeError, match="All 1 models failed"):
        chain.call([{"role": "user", "content": "hi"}])
    assert len(calls) == 1


def test_half_open_sqlite_admits_single_probe_across_instances(tmp_path):
    path = str(tmp_path / "shared-probe.sqlite3")
    initial = CircuitBreaker(
        "shared-probe", fail_max=1, reset_timeout=0,
        backend=SQLiteBackend(path),
    )
    initial.record_failure()
    assert initial.state == CircuitState.HALF_OPEN

    breakers = [
        CircuitBreaker("shared-probe", fail_max=1, reset_timeout=0,
                       backend=SQLiteBackend(path))
        for _ in range(10)
    ]
    results = []
    barrier = threading.Barrier(len(breakers))

    def attempt(breaker):
        barrier.wait()
        results.append(breaker.allow_request())

    threads = [threading.Thread(target=attempt, args=(b,)) for b in breakers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert all(not thread.is_alive() for thread in threads)
    assert results.count(True) == 1
    assert results.count(False) == len(breakers) - 1


def test_opened_circuit_stops_retrying_same_provider():
    from app.fallback import CircuitState

    calls = []

    def failing(messages, **kwargs):
        calls.append("primary")
        error = Exception("503 Service Unavailable")
        error.status_code = 503
        raise error

    def fallback(messages, **kwargs):
        calls.append("fallback")
        return "recovered"

    breaker = CircuitBreaker("primary-provider", fail_max=1, reset_timeout=60)
    chain = FallbackChain(
        [
            ModelConfig("primary", "primary-provider", failing, max_retries=5, base_delay=0),
            ModelConfig("secondary", "secondary-provider", fallback, max_retries=0),
        ],
        {"primary-provider": breaker},
    )
    result = chain.call([{"role": "user", "content": "hi"}])

    assert result["model"] == "secondary"
    assert calls == ["primary", "fallback"]
    assert breaker.state == CircuitState.OPEN
