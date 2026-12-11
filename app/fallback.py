"""Fallback chain and concurrency-safe circuit breaker for AGsGPT.

The circuit state can be process-local or shared through SQLite. SQLite writes
are serialized with BEGIN IMMEDIATE; HALF_OPEN admits one leased probe at a time.
"""
from __future__ import annotations

import copy
import json
import logging
import random
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterator

from .metrics import CIRCUIT_STATE, CIRCUIT_STATE_CHANGES, RETRY_TOTAL, LLM_CALL_DURATION

logger = logging.getLogger(__name__)


class ErrorType(Enum):
    TRANSIENT = "transient"
    PERMANENT = "permanent"
    DEGRADED = "degraded"


class CircuitState(Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half-open"


@dataclass
class ModelConfig:
    name: str
    provider: str
    call_fn: Callable[..., str]
    max_retries: int = 2
    base_delay: float = 1.0
    timeout: float = 30.0

    def __post_init__(self) -> None:
        if not self.name.strip() or not self.provider.strip():
            raise ValueError("name y provider no pueden estar vacíos")
        if not callable(self.call_fn):
            raise TypeError("call_fn debe ser invocable")
        if self.max_retries < 0:
            raise ValueError("max_retries no puede ser negativo")
        if self.base_delay < 0:
            raise ValueError("base_delay no puede ser negativo")
        if self.timeout <= 0:
            raise ValueError("timeout debe ser mayor que cero")


def _default_state() -> dict:
    return {
        "state": "closed",
        "opened_at": 0.0,
        "successes": 0,
        "failures": [],
        "probe_in_flight": False,
        "probe_started_at": 0.0,
    }


class MemoryBackend:
    """Estado en memoria: válido para un solo proceso."""

    def __init__(self) -> None:
        self._data: dict[str, dict] = {}
        self._lock = threading.RLock()

    @contextmanager
    def transaction(self, provider: str) -> Iterator[dict]:
        with self._lock:
            st = copy.deepcopy(self._data.get(provider, _default_state()))
            st.setdefault("probe_in_flight", False)
            st.setdefault("probe_started_at", 0.0)
            yield st
            self._data[provider] = st


class SQLiteBackend:
    """Estado SQLite compartido entre procesos, sin dependencias externas."""

    def __init__(self, path: str, timeout: float = 10.0) -> None:
        if timeout <= 0:
            raise ValueError("timeout SQLite debe ser mayor que cero")
        self.path = str(path)
        self.timeout = timeout
        if self.path == ":memory:":
            raise ValueError("SQLiteBackend necesita un fichero; usa MemoryBackend para memoria")
        Path(self.path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS circuit "
                "(provider TEXT PRIMARY KEY, data TEXT NOT NULL)"
            )
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(
            self.path, timeout=self.timeout, isolation_level=None
        )

    @contextmanager
    def transaction(self, provider: str) -> Iterator[dict]:
        conn = self._connect()
        begun = False
        try:
            conn.execute("BEGIN IMMEDIATE")
            begun = True
            row = conn.execute(
                "SELECT data FROM circuit WHERE provider = ?", (provider,)
            ).fetchone()
            st = json.loads(row[0]) if row else _default_state()
            # Backward compatibility with databases created by earlier versions.
            st.setdefault("probe_in_flight", False)
            st.setdefault("probe_started_at", 0.0)
            yield st
            conn.execute(
                "INSERT INTO circuit (provider, data) VALUES (?, ?) "
                "ON CONFLICT(provider) DO UPDATE SET data = excluded.data",
                (provider, json.dumps(st)),
            )
            conn.execute("COMMIT")
            begun = False
        except BaseException:
            if begun:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    logger.exception("No se pudo revertir la transacción SQLite")
            raise
        finally:
            conn.close()


class CircuitBreaker:
    def __init__(
        self,
        provider: str,
        fail_max: int = 5,
        reset_timeout: float = 30.0,
        success_threshold: int = 3,
        backend: MemoryBackend | SQLiteBackend | None = None,
        failure_window: float = 30.0,
        probe_lease_timeout: float = 60.0,
    ) -> None:
        if not provider.strip():
            raise ValueError("provider no puede estar vacío")
        if fail_max < 1 or success_threshold < 1:
            raise ValueError("fail_max y success_threshold deben ser >= 1")
        if reset_timeout < 0 or failure_window <= 0 or probe_lease_timeout <= 0:
            raise ValueError("los tiempos del circuit breaker no son válidos")
        self.provider = provider
        self.fail_max = fail_max
        self.reset_timeout = reset_timeout
        self.success_threshold = success_threshold
        self.failure_window = failure_window
        self.probe_lease_timeout = probe_lease_timeout
        self.backend = backend or MemoryBackend()
        with self.backend.transaction(provider) as st:
            current = st["state"]
        CIRCUIT_STATE.labels(provider=provider).set(
            {"closed": 0, "open": 1, "half-open": 2}[current]
        )

    def _maybe_half_open(self, st: dict, events: list) -> None:
        if (
            st["state"] == CircuitState.OPEN.value
            and time.time() - st["opened_at"] >= self.reset_timeout
        ):
            st["probe_in_flight"] = False
            st["probe_started_at"] = 0.0
            self._set(st, CircuitState.HALF_OPEN, events)

    def _set(self, st: dict, new: CircuitState, events: list) -> None:
        old = st["state"]
        st["state"] = new.value
        if new == CircuitState.OPEN:
            st["opened_at"] = time.time()
            st["successes"] = 0
            st["probe_in_flight"] = False
            st["probe_started_at"] = 0.0
        elif new == CircuitState.CLOSED:
            st["failures"] = []
            st["successes"] = 0
            st["probe_in_flight"] = False
            st["probe_started_at"] = 0.0
        events.append((old, new.value))

    def _emit(self, events: list) -> None:
        for old, new in events:
            CIRCUIT_STATE.labels(provider=self.provider).set(
                {"closed": 0, "open": 1, "half-open": 2}[new]
            )
            CIRCUIT_STATE_CHANGES.labels(
                provider=self.provider, from_state=old, to_state=new
            ).inc()
            log_fn = logger.critical if new == CircuitState.OPEN.value else logger.info
            log_fn("Circuit [%s] %s → %s", self.provider, old, new)

    @property
    def state(self) -> CircuitState:
        events: list = []
        with self.backend.transaction(self.provider) as st:
            self._maybe_half_open(st, events)
            current = st["state"]
        self._emit(events)
        return CircuitState(current)

    def failure_count(self) -> int:
        now = time.time()
        with self.backend.transaction(self.provider) as st:
            st["failures"] = [
                t for t in st["failures"] if now - t < self.failure_window
            ]
            return len(st["failures"])

    def allow_request(self) -> bool:
        """Atomically admit a request; only one HALF_OPEN probe may be active."""
        events: list = []
        now = time.time()
        with self.backend.transaction(self.provider) as st:
            self._maybe_half_open(st, events)
            state = st["state"]
            if state == CircuitState.OPEN.value:
                allowed = False
            elif state == CircuitState.CLOSED.value:
                allowed = True
            else:
                lease_expired = (
                    st["probe_in_flight"]
                    and now - st["probe_started_at"] >= self.probe_lease_timeout
                )
                if lease_expired:
                    st["probe_in_flight"] = False
                allowed = not st["probe_in_flight"]
                if allowed:
                    st["probe_in_flight"] = True
                    st["probe_started_at"] = now
        self._emit(events)
        return allowed

    def release_probe(self) -> None:
        """Release a HALF_OPEN probe when an outcome is neutral (e.g. context limit)."""
        with self.backend.transaction(self.provider) as st:
            if st["state"] == CircuitState.HALF_OPEN.value:
                st["probe_in_flight"] = False
                st["probe_started_at"] = 0.0

    def record_success(self) -> None:
        events: list = []
        with self.backend.transaction(self.provider) as st:
            self._maybe_half_open(st, events)
            if st["state"] == CircuitState.HALF_OPEN.value:
                st["probe_in_flight"] = False
                st["probe_started_at"] = 0.0
                st["successes"] += 1
                if st["successes"] >= self.success_threshold:
                    self._set(st, CircuitState.CLOSED, events)
            elif st["state"] == CircuitState.CLOSED.value:
                # A successful request breaks a consecutive-failure streak.
                st["failures"] = []
        self._emit(events)

    def record_failure(self) -> None:
        events: list = []
        with self.backend.transaction(self.provider) as st:
            self._maybe_half_open(st, events)
            now = time.time()
            st["failures"] = [
                t for t in st["failures"] if now - t < self.failure_window
            ] + [now]
            if st["state"] == CircuitState.HALF_OPEN.value:
                self._set(st, CircuitState.OPEN, events)
            elif (
                st["state"] == CircuitState.CLOSED.value
                and len(st["failures"]) >= self.fail_max
            ):
                self._set(st, CircuitState.OPEN, events)
        self._emit(events)


class FallbackChain:
    def __init__(
        self,
        models: list[ModelConfig],
        breakers: dict[str, CircuitBreaker],
        overall_timeout: float | None = 120.0,
    ) -> None:
        if not models:
            raise ValueError("La cadena necesita al menos un modelo")
        if overall_timeout is not None and overall_timeout <= 0:
            raise ValueError("overall_timeout debe ser mayor que cero o None")
        self.models = list(models)
        self.breakers = dict(breakers)
        self.overall_timeout = overall_timeout

    def call(self, messages: list[dict], **kwargs) -> dict[str, Any]:
        if not isinstance(messages, list):
            raise TypeError("messages debe ser una lista")
        if not messages:
            raise ValueError("messages no puede estar vacío")
        if any(not isinstance(message, dict) for message in messages):
            raise TypeError("cada elemento de messages debe ser un diccionario")
        original_messages = copy.deepcopy(messages)
        deadline = (
            time.monotonic() + self.overall_timeout
            if self.overall_timeout is not None else None
        )
        last_error: Exception | None = None
        total_attempts = 0

        for model in self.models:
            breaker = self.breakers.get(model.provider)
            if breaker and not breaker.allow_request():
                logger.info("Skipping %s (circuit %s open)", model.name, model.provider)
                continue

            failed_transient = 0
            truncated = False
            working_messages = copy.deepcopy(original_messages)

            while True:
                if deadline is not None and time.monotonic() >= deadline:
                    last_error = TimeoutError("Se agotó el presupuesto temporal de FallbackChain")
                    break

                total_attempts += 1
                t0 = time.monotonic()
                try:
                    call_kwargs = dict(kwargs)
                    effective_timeout = model.timeout
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            last_error = TimeoutError("Se agotó el presupuesto temporal de FallbackChain")
                            break
                        effective_timeout = min(effective_timeout, remaining)
                    call_kwargs["timeout"] = effective_timeout
                    result = model.call_fn(working_messages, **call_kwargs)
                    if not isinstance(result, str):
                        raise TypeError(
                            f"El modelo {model.name} devolvió {type(result).__name__}; se esperaba str"
                        )
                    LLM_CALL_DURATION.labels(model=model.name, status="ok").observe(
                        time.monotonic() - t0
                    )
                    if breaker:
                        breaker.record_success()
                    return {
                        "content": result,
                        "model": model.name,
                        "is_fallback": model.name != self.models[0].name,
                        "attempts": total_attempts,
                    }
                except Exception as e:
                    err_type = self._classify(e)
                    LLM_CALL_DURATION.labels(
                        model=model.name, status=err_type.value
                    ).observe(time.monotonic() - t0)
                    last_error = e

                    if err_type == ErrorType.DEGRADED:
                        if breaker:
                            breaker.release_probe()
                        if truncated:
                            break
                        working_messages = self._truncate(working_messages)
                        truncated = True
                        RETRY_TOTAL.labels(
                            model=model.name, error_type=err_type.value
                        ).inc()
                        continue

                    if breaker:
                        breaker.record_failure()
                        # Stop retrying when a HALF_OPEN probe or threshold opens it.
                        if breaker.state == CircuitState.OPEN:
                            break
                    if err_type == ErrorType.PERMANENT:
                        break

                    failed_transient += 1
                    if failed_transient > model.max_retries:
                        break
                    RETRY_TOTAL.labels(
                        model=model.name, error_type=err_type.value
                    ).inc()
                    delay = model.base_delay * (2 ** (failed_transient - 1))
                    delay += random.uniform(0, min(0.5, max(0.0, delay * 0.1)))
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        delay = min(delay, remaining)
                    if delay:
                        time.sleep(delay)

        raise RuntimeError(
            f"All {len(self.models)} models failed after {total_attempts} attempts. "
            f"Last: {last_error}"
        ) from last_error

    @staticmethod
    def _classify(e: Exception) -> ErrorType:
        if isinstance(e, (KeyError, ValueError)):
            return ErrorType.PERMANENT
        status = getattr(e, "status_code", None) or getattr(e, "status", None)
        msg = str(e).lower()
        if status in (401, 402, 403):
            return ErrorType.PERMANENT
        if status == 429 and any(w in msg for w in ("quota", "spend", "billing")):
            return ErrorType.PERMANENT
        if any(w in msg for w in ("authentication", "invalid_api_key", "api_key")):
            return ErrorType.PERMANENT
        if status in (408, 429, 500, 502, 503, 529):
            return ErrorType.TRANSIENT
        if "context_length" in msg or "maximum context" in msg:
            return ErrorType.DEGRADED
        return ErrorType.TRANSIENT

    @staticmethod
    def _truncate(messages: list[dict]) -> list[dict]:
        if len(messages) <= 2:
            return messages
        system = [m for m in messages if m.get("role") == "system"]
        non_system = [m for m in messages if m.get("role") != "system"]
        keep = max(1, int(len(non_system) * 0.3))
        return system + non_system[-keep:]
