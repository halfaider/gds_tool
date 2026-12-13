"""Destination 요청 제한, 재시도 정책 및 캐시 기반 쿨다운 관리."""

import json
import math
import time
from dataclasses import dataclass
from typing import Any

from ..cache import get_dispatch_cache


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
    except (TypeError, ValueError, OverflowError):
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
        base = float(base_seconds)
        maximum = float(max_seconds)
    except (TypeError, ValueError, OverflowError):
        attempt, base, maximum = 0, 1.0, MAX_BACKOFF_SECONDS
    if not math.isfinite(base) or base <= 0:
        base = 1.0
    if not math.isfinite(maximum) or maximum <= 0:
        maximum = MAX_BACKOFF_SECONDS
    return min(maximum, max(0.1, base) * (2 ** min(attempt, 20)))


def get_retry_decision(
    result: dict[str, Any], retry_count: int, max_retries: int,
) -> RetryDecision | None:
    """응답과 재시도 횟수에 따라 다음 재시도 예약 정보를 반환한다."""
    if not is_retryable_response(result):
        return None

    try:
        attempt = max(0, int(retry_count or 0))
        retry_limit = max(0, int(max_retries or 0))
    except (TypeError, ValueError, OverflowError):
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
        except (TypeError, ValueError, OverflowError):
            retry_after = 0.0
        wait_seconds = (
            min(MAX_BACKOFF_SECONDS, max(0.1, retry_after))
            if math.isfinite(retry_after) and retry_after > 0
            else calculate_exponential_backoff(attempt)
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


def get_cache_cooldown_remaining(key: str) -> float:
    """공용 캐시에 저장된 제한 종료 시각으로부터 남은 시간을 반환한다."""
    cache = get_dispatch_cache()
    if not cache.available:
        return 0.0
    value = cache.get(key)
    if value is None:
        return 0.0
    try:
        if isinstance(value, bytes):
            value = value.decode()
        remaining = float(value) - time.time()
    except (TypeError, ValueError, UnicodeError, OverflowError):
        return 0.0
    # 비정상 캐시 값이 무한 대기를 만들지 않도록 유한한 값만 적용한다.
    if not math.isfinite(remaining):
        return 0.0
    # 만료 항목 삭제는 공용 캐시 TTL에 맡겨 새 쿨다운 저장과의 경쟁을 피한다.
    return remaining if remaining > 0 else 0.0


def set_cache_cooldown(key: str, wait_seconds: float) -> None:
    """기존 제한보다 늦은 종료 시각을 공용 캐시에 저장한다."""
    try:
        wait_seconds = float(wait_seconds)
    except (TypeError, ValueError, OverflowError):
        return
    if not math.isfinite(wait_seconds) or wait_seconds <= 0:
        return
    wait_seconds = min(wait_seconds, MAX_BACKOFF_SECONDS)
    cache = get_dispatch_cache()
    if not cache.available:
        return

    def update_cooldown(current: Any) -> tuple[str, int, None]:
        """기존 만료 시각과 새 대기 시간 중 더 늦은 값을 저장한다."""
        now = time.time()
        current_until = now
        if current is not None:
            try:
                if isinstance(current, bytes):
                    current = current.decode()
                stored_until = float(current)
                current_until = (
                    max(now, stored_until)
                    if math.isfinite(stored_until) else now
                )
            except (TypeError, ValueError, UnicodeError, OverflowError):
                current_until = now
        until = max(current_until, now + float(wait_seconds))
        return str(until), max(1, int(until - now) + 2), None

    cache.update(key, update_cooldown)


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
        except (TypeError, ValueError, OverflowError):
            wait_seconds = 0.0
    else:
        try:
            wait_seconds = float(log_data.get('reset_after') or 0)
        except (TypeError, ValueError, OverflowError):
            wait_seconds = 0.0

    if math.isfinite(wait_seconds) and wait_seconds > 0:
        _set_cooldown(destination_id, wait_seconds)


def acquire_rate_limit_slot(destination_id: int | str | None, count: int, period: int) -> float:
    """공용 캐시에 기록한 최근 요청 시각으로 슬라이딩 윈도우 제한을 확인한다."""
    try:
        count = int(count or 0)
        period = int(period or 1)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    cache = get_dispatch_cache()
    if count <= 0 or period <= 0 or destination_id is None or not cache.available:
        return 0.0

    key = f'fp_destination_window:{destination_id}'

    def update_window(
        value: Any,
    ) -> tuple[list[float] | None, int | None, float]:
        """최근 요청 시각을 정리하고 새 요청 슬롯을 원자적으로 예약한다."""
        now = time.time()
        if isinstance(value, bytes):
            try:
                value = value.decode()
            except UnicodeError:
                value = ''
        if isinstance(value, str):
            try:
                timestamps = json.loads(value) if value else []
            except (TypeError, ValueError):
                timestamps = []
        else:
            timestamps = value or []
        if not isinstance(timestamps, list):
            timestamps = []

        recent_timestamps: list[float] = []
        for timestamp in timestamps:
            try:
                timestamp = float(timestamp)
            except (TypeError, ValueError, OverflowError):
                continue
            age = now - timestamp
            if math.isfinite(timestamp) and 0 <= age < period:
                recent_timestamps.append(timestamp)

        if len(recent_timestamps) >= count:
            oldest = min(recent_timestamps)
            wait_seconds = max(
                0.2, min(60.0, oldest + period - now + 0.05),
            )
            return None, None, wait_seconds

        recent_timestamps.append(now)
        return recent_timestamps, period + 5, 0.0

    return cache.update(key, update_window)
