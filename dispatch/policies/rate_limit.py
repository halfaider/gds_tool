"""Destination 요청 제한, 재시도 정책 및 캐시 기반 쿨다운 관리."""

import json
import time
from dataclasses import dataclass
from threading import Lock
from typing import Any

from ...setup import P


MAX_RETRIES = 10
DEFAULT_BACKOFF_SECONDS = 3.0
MAX_BACKOFF_SECONDS = 3600.0
RETRYABLE_STATUS_CODES = (429, 503)
RETRYABLE_STATUSES = ('TIMEOUT', 'NETWORK_ERROR')

__all__ = [
    'MAX_RETRIES',
    'DEFAULT_BACKOFF_SECONDS',
    'MAX_BACKOFF_SECONDS',
    'RETRYABLE_STATUS_CODES',
    'RETRYABLE_STATUSES',
    'RetryDecision',
    'get_max_retries',
    'is_retryable_response',
    'calculate_exponential_backoff',
    'get_retry_decision',
    'get_cache_cooldown_remaining',
    'set_cache_cooldown',
    'get_destination_cooldown_remaining',
    'acquire_rate_limit_slot',
    'apply_destination_rate_limit',
]

_RATE_LIMIT_WARNING_SHOWN = False
_RATE_LIMIT_LOCK = Lock()


@dataclass(frozen=True)
class RetryDecision:
    """재시도할 요청의 대기 시간과 분류를 보관한다."""

    kind: str
    wait_seconds: float
    reason: str
    status_code: int | None


def get_max_retries(configured_retries: int | None = None) -> int:
    """설정된 재시도 횟수를 0~10회 범위로 제한해 반환한다."""
    try:
        configured = int(configured_retries or 0)
    except (TypeError, ValueError):
        configured = 0
    return min(MAX_RETRIES, max(0, configured))


def is_retryable_response(result: dict[str, Any]) -> bool:
    """HTTP Rate Limit 응답 또는 일시적인 네트워크 오류인지 판별한다."""
    try:
        status_code = int(result.get('status_code') or 0)
    except (TypeError, ValueError, OverflowError):
        status_code = 0
    status = str(result.get('status') or '').upper()
    return status_code in RETRYABLE_STATUS_CODES or status in RETRYABLE_STATUSES


def calculate_exponential_backoff(
    retry_count: int,
    base_seconds: float = 1.0,
    max_seconds: float = MAX_BACKOFF_SECONDS,
) -> float:
    """재시도 횟수에 비례해 지수 백오프 대기 시간을 계산한다."""
    try:
        attempt = max(0, int(retry_count or 0))
        base = max(0.1, float(base_seconds))
        maximum = max(0.1, float(max_seconds))
    except (TypeError, ValueError):
        attempt, base, maximum = 0, 1.0, MAX_BACKOFF_SECONDS
    return min(maximum, base * (2 ** min(attempt, 20)))


def get_retry_decision(
    result: dict[str, Any], retry_count: int, max_retries: int,
) -> RetryDecision | None:
    """응답과 재시도 횟수에 따라 다음 재시도 예약 정보를 반환한다."""
    if not is_retryable_response(result):
        return None

    try:
        attempt = max(0, int(retry_count or 0))
        retry_limit = max(0, int(max_retries or 0))
    except (TypeError, ValueError):
        attempt, retry_limit = 0, 0
    if attempt >= retry_limit:
        return None

    status_code = result.get('status_code')
    try:
        status_code = int(status_code) if status_code is not None else None
    except (TypeError, ValueError, OverflowError):
        status_code = None

    if status_code in RETRYABLE_STATUS_CODES:
        try:
            retry_after = float(result.get('retry_after') or 0)
        except (TypeError, ValueError):
            retry_after = 0.0
        wait_seconds = (
            min(MAX_BACKOFF_SECONDS, max(0.1, retry_after))
            if retry_after > 0 else calculate_exponential_backoff(attempt)
        )
        kind = 'rate_limit' if status_code == 429 else 'http'
        reason = f'HTTP {status_code} 응답으로 {wait_seconds:.1f}초 후 재시도 예정'
    else:
        status = str(result.get('status') or 'NETWORK_ERROR').upper()
        wait_seconds = calculate_exponential_backoff(
            attempt, base_seconds=DEFAULT_BACKOFF_SECONDS,
        )
        kind = 'transient'
        reason = f'{status} 응답 후 {wait_seconds:.1f}초 대기'

    return RetryDecision(kind, wait_seconds, reason, status_code)


def _warn_rate_limit_fallback(exc: Exception) -> None:
    """캐시 장애로 요청 제한이 fail-open 처리됨을 한 번 경고한다."""
    global _RATE_LIMIT_WARNING_SHOWN
    if not _RATE_LIMIT_WARNING_SHOWN:
        P.logger.warning(
            'Dispatch rate limiting is fail-open because framework cache access failed: %s',
            exc,
        )
        _RATE_LIMIT_WARNING_SHOWN = True


def get_cache_cooldown_remaining(key: str) -> float:
    """캐시에 저장된 제한 종료 시각으로부터 남은 시간을 반환한다.

    캐시를 사용할 수 없으면 가용성을 위해 fail-open으로 처리하고 경고를 남긴다.
    """
    cache = getattr(P, 'cache', None)
    if cache is None:
        _warn_rate_limit_fallback(
            RuntimeError('Framework cache is unavailable; cooldown lookup is fail-open'),
        )
        return 0.0
    try:
        value = cache.get(key)
        if value is None:
            return 0.0
        if isinstance(value, bytes):
            value = value.decode()
        remaining = float(value) - time.time()
        if remaining <= 0:
            # TTL 만료는 캐시에 맡긴다. 여기서 삭제하면 새 쿨다운 저장과 경쟁할 수 있다.
            return 0.0
        return remaining
    except Exception as exc:
        _warn_rate_limit_fallback(exc)
        return 0.0


def set_cache_cooldown(key: str, wait_seconds: float) -> None:
    """기존 제한보다 늦은 종료 시각을 프레임워크 캐시에 저장한다."""
    if wait_seconds <= 0:
        return
    cache = getattr(P, 'cache', None)
    if cache is None:
        _warn_rate_limit_fallback(
            RuntimeError('Framework cache is unavailable; cooldown update is fail-open'),
        )
        return
    try:
        with _RATE_LIMIT_LOCK:
            now = time.time()
            current_until = now
            current = cache.get(key)
            if current is not None:
                if isinstance(current, bytes):
                    current = current.decode()
                current_until = max(now, float(current))
            until = max(current_until, now + float(wait_seconds))
            cache.set(key, str(until), ex=max(1, int(until - now) + 2))
    except Exception as exc:
        _warn_rate_limit_fallback(exc)


def get_destination_cooldown_remaining(destination_id: int | None) -> float:
    """Destination에 설정된 남은 쿨다운 시간을 반환한다."""
    if destination_id is None:
        return 0.0
    return get_cache_cooldown_remaining(f'fp_destination_cooldown:{destination_id}')


def _set_cooldown(destination_id: int | None, wait_sec: float) -> None:
    """Destination의 쿨다운 종료 시각을 프레임워크 캐시에 저장한다."""
    if destination_id is None:
        return
    set_cache_cooldown(f'fp_destination_cooldown:{destination_id}', wait_sec)


def apply_destination_rate_limit(
    destination_id: int | None, log_data: dict[str, Any],
) -> None:
    """일반 HTTP 응답의 Retry-After 또는 남은 Rate Limit을 Destination 쿨다운에 반영한다."""
    try:
        status_code = int(log_data.get('status_code') or 0)
    except (TypeError, ValueError, OverflowError):
        status_code = 0

    if status_code in RETRYABLE_STATUS_CODES:
        try:
            wait_seconds = float(log_data.get('retry_after') or 0)
        except (TypeError, ValueError):
            wait_seconds = 0.0
    else:
        try:
            wait_seconds = float(log_data.get('reset_after') or 0)
        except (TypeError, ValueError):
            wait_seconds = 0.0

    if wait_seconds > 0:
        _set_cooldown(destination_id, wait_seconds)


def acquire_rate_limit_slot(destination_id: int | str | None, count: int, period: int) -> float:
    """캐시에 기록한 최근 요청 시각으로 슬라이딩 윈도우 제한을 확인한다."""
    count = int(count or 0)
    period = int(period or 1)
    cache = getattr(P, 'cache', None)
    if count <= 0 or period <= 0 or destination_id is None or cache is None:
        if cache is None:
            _warn_rate_limit_fallback(
                RuntimeError('Framework cache is unavailable; rate-limit slot is fail-open'),
            )
        return 0.0

    key = f'fp_destination_window:{destination_id}'
    now = time.time()
    try:
        with _RATE_LIMIT_LOCK:
            value = cache.get(key)
            timestamps = json.loads(value) if value else []
            if not isinstance(timestamps, list):
                timestamps = []
            timestamps = [
                float(timestamp) for timestamp in timestamps
                if now - float(timestamp) < period
            ]

            if len(timestamps) >= count:
                oldest = min(timestamps)
                return max(0.2, min(60.0, oldest + period - now + 0.05))

            timestamps.append(now)
            cache.set(key, json.dumps(timestamps), ex=period + 5)
            return 0.0
    except Exception as exc:
        _warn_rate_limit_fallback(exc)
        return 0.0
