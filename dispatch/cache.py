"""Dispatch 전체에서 공유하는 플러그인 캐시, TTL, LRU 및 스레드 잠금."""

import json
import math
import time
from collections import OrderedDict
from contextlib import contextmanager
from threading import Lock, RLock
from typing import Any, Callable, Generator

from ..setup import P


CACHE_MAX_ENTRIES = 5000
CACHE_EXPIRY_CLEANUP_INTERVAL = 128
_ENVELOPE_MARKER = '__dispatch_cache__'
_ENVELOPE_VERSION = 1

_CACHE: 'DispatchCache | None' = None
_CACHE_INIT_LOCK = Lock()


class DispatchCache:
    """플러그인 캐시 backend에 일관된 TTL·용량·동시성 정책을 제공한다."""

    def __init__(
        self,
        backend: Any,
        max_entries: int = CACHE_MAX_ENTRIES,
        logger: Any = None,
    ) -> None:
        self.backend = backend
        self.max_entries = max(1, int(max_entries))
        self.logger = logger or getattr(P, 'logger', None)
        self._state_lock = RLock()
        self._key_locks: dict[str, tuple[RLock, int]] = {}
        self._local_entries: OrderedDict[str, float | None] = OrderedDict()
        self._operations_since_expiry_cleanup = 0
        self._warning_shown = False
        self._warning_lock = Lock()

    @property
    def available(self) -> bool:
        """캐시 backend 사용 가능 여부를 반환하고 비활성 상태를 경고한다."""
        if self.backend is None:
            self._warn_unavailable(
                RuntimeError('Framework plugin cache is unavailable'),
            )
            return False
        return True

    def _warn_unavailable(self, exc: Exception) -> None:
        """캐시 오류를 인스턴스마다 한 번만 기록한다."""
        with self._warning_lock:
            if self._warning_shown:
                return
            self._warning_shown = True
            if self.logger is None:
                return
            try:
                warning_logger = getattr(self.logger, 'warning', None)
                if callable(warning_logger):
                    warning_logger(
                        'Dispatch cache is unavailable; continuing without cache: %s',
                        exc,
                    )
            except Exception:
                # Logging failure must not break the cache fail-open path.
                return

    @contextmanager
    def lock(self, key: str) -> Generator[None, None, None]:
        """같은 키의 갱신을 직렬화하고 사용이 끝난 잠금 객체를 정리한다."""
        with self._state_lock:
            entry = self._key_locks.get(key)
            key_lock = entry[0] if entry else RLock()
            active_users = entry[1] if entry else 0
            self._key_locks[key] = (key_lock, active_users + 1)

        key_lock.acquire()
        try:
            yield
        finally:
            key_lock.release()
            with self._state_lock:
                entry = self._key_locks.get(key)
                if entry is not None and entry[0] is key_lock:
                    if entry[1] <= 1:
                        self._key_locks.pop(key, None)
                    else:
                        self._key_locks[key] = (key_lock, entry[1] - 1)

    def _track_entry(self, key: str, expires_at: float | None) -> list[str]:
        """현재 프로세스에서 확인한 키를 추적하고 만료·용량 초과 키를 반환한다."""
        now = time.time()
        removed_keys: list[str] = []
        with self._state_lock:
            self._operations_since_expiry_cleanup += 1
            if (
                self._operations_since_expiry_cleanup
                >= CACHE_EXPIRY_CLEANUP_INTERVAL
            ):
                self._operations_since_expiry_cleanup = 0
                for entry_key, entry_expiry in list(self._local_entries.items()):
                    if entry_expiry is not None and entry_expiry <= now:
                        self._local_entries.pop(entry_key, None)
                        removed_keys.append(entry_key)

            self._local_entries[key] = expires_at
            self._local_entries.move_to_end(key)
            while len(self._local_entries) > self.max_entries:
                evicted_key, _expiry = self._local_entries.popitem(last=False)
                removed_keys.append(evicted_key)

        return removed_keys

    def _delete_evicted_key(self, key: str) -> None:
        """최근 다시 저장된 키를 건드리지 않고 LRU에서 밀려난 값을 제거한다."""
        with self.lock(key):
            with self._state_lock:
                if key in self._local_entries:
                    return
            self._delete_backend_key(key)

    def _delete_backend_key(self, key: str) -> None:
        """backend에서 키 하나를 제거한다."""
        if self.backend is None:
            return
        try:
            self.backend.delete(key)
        except Exception as exc:
            self._warn_unavailable(exc)

    def _get_locked(self, key: str) -> tuple[Any, list[str]]:
        """해당 키 잠금을 보유한 상태에서 값을 읽고 만료를 정리한다."""
        try:
            raw_value = self.backend.get(key)
        except Exception as exc:
            self._warn_unavailable(exc)
            return None, []

        if raw_value is None:
            with self._state_lock:
                self._local_entries.pop(key, None)
            return None, []

        try:
            decoded = raw_value
            if isinstance(decoded, bytes):
                decoded = decoded.decode('utf-8')
            if isinstance(decoded, str):
                try:
                    decoded = json.loads(decoded)
                except (TypeError, ValueError, json.JSONDecodeError):
                    decoded = raw_value.decode('utf-8') if isinstance(raw_value, bytes) else raw_value

            if (
                isinstance(decoded, dict)
                and decoded.get(_ENVELOPE_MARKER) == _ENVELOPE_VERSION
            ):
                expires_at = decoded.get('expires_at')
                if expires_at is not None:
                    expires_at = float(expires_at)
                    if not math.isfinite(expires_at) or expires_at <= time.time():
                        self._delete_backend_key(key)
                        with self._state_lock:
                            self._local_entries.pop(key, None)
                        return None, []
                return decoded.get('value'), self._track_entry(key, expires_at)
        except Exception as exc:
            self._warn_unavailable(exc)
            self._delete_backend_key(key)
            with self._state_lock:
                self._local_entries.pop(key, None)
            return None, []

        # 공통 캐시 적용 전 값도 LRU 용량에는 포함하되 기존 backend TTL은 유지한다.
        return decoded, self._track_entry(key, None)

    def get(self, key: str) -> Any:
        """만료 여부를 확인한 값을 반환하며 이전 형식의 임시 캐시 값도 읽는다."""
        if not self.available:
            return None
        with self.lock(key):
            value, removed_keys = self._get_locked(key)

        for removed_key in removed_keys:
            if removed_key != key:
                self._delete_evicted_key(removed_key)
        return value

    def _set_locked(
        self,
        key: str,
        value: Any,
        ttl_seconds: int | float | None,
    ) -> tuple[bool, list[str]]:
        """해당 키 잠금을 보유한 상태에서 envelope를 저장한다."""
        try:
            ttl = (
                None if ttl_seconds is None else float(ttl_seconds)
            )
        except (TypeError, ValueError, OverflowError):
            return False, []
        if ttl is not None:
            if not math.isfinite(ttl):
                return False, []
            ttl = max(1.0, ttl)
        expires_at = time.time() + ttl if ttl is not None else None
        if expires_at is not None and not math.isfinite(expires_at):
            return False, []
        payload = {
            _ENVELOPE_MARKER: _ENVELOPE_VERSION,
            'expires_at': expires_at,
            'value': value,
        }
        try:
            self.backend.set(
                key,
                json.dumps(payload, ensure_ascii=False),
                ex=max(1, math.ceil(ttl)) if ttl is not None else None,
            )
        except Exception as exc:
            self._warn_unavailable(exc)
            return False, []
        return True, self._track_entry(key, expires_at)

    def set(
        self,
        key: str,
        value: Any,
        ttl_seconds: int | float | None = None,
    ) -> bool:
        """값을 공통 envelope로 저장해 backend 종류와 관계없이 TTL을 보장한다."""
        if not self.available:
            return False
        with self.lock(key):
            success, removed_keys = self._set_locked(key, value, ttl_seconds)
        for removed_key in removed_keys:
            if removed_key != key:
                self._delete_evicted_key(removed_key)
        return success

    def delete(self, key: str) -> None:
        """backend와 현재 프로세스의 LRU 추적 정보에서 키를 제거한다."""
        with self.lock(key):
            with self._state_lock:
                self._local_entries.pop(key, None)
            self._delete_backend_key(key)

    def delete_if(
        self, key: str, predicate: Callable[[Any], bool],
    ) -> bool:
        """키 잠금 안에서 현재 값이 조건에 맞을 때만 캐시 항목을 제거한다."""
        if not self.available:
            return False

        with self.lock(key):
            current, removed_keys = self._get_locked(key)
            deleted = predicate(current)
            if deleted:
                self._delete_backend_key(key)
                with self._state_lock:
                    self._local_entries.pop(key, None)

        for removed_key in removed_keys:
            if removed_key != key:
                self._delete_evicted_key(removed_key)
        return deleted

    def get_or_set(
        self,
        key: str,
        loader: Callable[[], Any],
        ttl_seconds: int | float,
    ) -> tuple[Any, bool]:
        """동일 키 loader 실행을 합치고 값과 cache hit 여부를 반환한다."""
        return self.get_or_resolve(
            key,
            loader,
            ttl_seconds=ttl_seconds,
            validator=lambda value: value is not None,
        )

    def get_or_resolve(
        self,
        key: str,
        loader: Callable[[], Any],
        ttl_seconds: int | float,
        validator: Callable[[Any], bool],
    ) -> tuple[Any, bool]:
        """동일 키 loader 실행을 합치고 유효한 캐시 값만 재사용한다."""
        if not self.available:
            return loader(), False

        with self.lock(key):
            cached, removed_keys = self._get_locked(key)
            if cached is not None and validator(cached):
                result = cached, True
                added_keys: list[str] = []
            else:
                if cached is not None:
                    self._delete_backend_key(key)
                    with self._state_lock:
                        self._local_entries.pop(key, None)
                value = loader()
                if validator(value):
                    _stored, added_keys = self._set_locked(
                        key, value, ttl_seconds,
                    )
                else:
                    added_keys = []
                result = value, False

        for removed_key in removed_keys + added_keys:
            if removed_key != key:
                self._delete_evicted_key(removed_key)
        return result

    def refresh(
        self,
        key: str,
        loader: Callable[[], Any],
        ttl_seconds: int | float,
    ) -> Any:
        """기존 값을 먼저 무효화하고 같은 키의 새 값을 원자적으로 조회·저장한다."""
        if not self.available:
            return loader()

        with self.lock(key):
            self._delete_backend_key(key)
            with self._state_lock:
                self._local_entries.pop(key, None)
            value = loader()
            _stored, removed_keys = self._set_locked(key, value, ttl_seconds)

        for removed_key in removed_keys:
            if removed_key != key:
                self._delete_evicted_key(removed_key)
        return value

    def update(
        self,
        key: str,
        updater: Callable[[Any], tuple[Any | None, int | float | None, Any]],
    ) -> Any:
        """기존 값을 읽고 updater의 결과를 같은 키 잠금 안에서 저장한다."""
        if not self.available:
            _value, _ttl, result = updater(None)
            return result

        with self.lock(key):
            current, removed_keys = self._get_locked(key)
            new_value, ttl_seconds, result = updater(current)
            if new_value is None:
                added_keys: list[str] = []
            else:
                _stored, added_keys = self._set_locked(
                    key, new_value, ttl_seconds,
                )

        for removed_key in removed_keys + added_keys:
            if removed_key != key:
                self._delete_evicted_key(removed_key)
        return result


def get_dispatch_cache() -> DispatchCache:
    """GDS Tool 플러그인 캐시를 사용하는 공용 Dispatch 캐시를 반환한다."""
    global _CACHE

    with _CACHE_INIT_LOCK:
        if _CACHE is None:
            _CACHE = DispatchCache(
                getattr(P, 'cache', None),
                logger=getattr(P, 'logger', None),
            )
        return _CACHE
