"""실행 순서별 Destination 이벤트 버퍼링 시각을 계산한다."""

from datetime import datetime, timedelta
from typing import Any


DEBOUNCE_MAX_WAIT_SECONDS = 3600


def get_buffer_settings(destination_dict: dict[str, Any]) -> dict[str, Any]:
    """Destination 설정에서 batch/debounce 전략과 대기 시간을 읽는다."""
    raw = destination_dict.get('buffer') or {}
    strategy = str(raw.get('strategy') or 'batch').lower()
    if strategy not in ('batch', 'debounce'):
        strategy = 'batch'

    try:
        interval = max(0.0, float(raw.get('interval') or 0))
    except (TypeError, ValueError):
        interval = 0.0

    return {
        'strategy': strategy,
        'interval': interval,
    }


def get_active_buffer_settings(
    destinations: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """버퍼링이 활성화된 실행 동작의 설정만 반환한다."""
    settings = [get_buffer_settings(destination) for destination in destinations]
    return [item for item in settings if item['interval'] > 0]


def create_buffer_stage_state(
    batch_started: datetime,
    debounce_updated: datetime | None = None,
) -> dict[str, str]:
    """실행 순서에 공통으로 적용할 Batch 및 Debounce 기준 시각을 만든다."""
    debounce_time = debounce_updated or batch_started
    return {
        'batch_started': batch_started.isoformat(),
        'debounce_updated': debounce_time.isoformat(),
    }


def normalize_buffer_stage_state(
    state: Any,
    default_time: datetime,
) -> dict[str, str]:
    """저장된 버퍼 상태를 검증하고 누락된 기준 시각을 보완한다."""
    state = state if isinstance(state, dict) else {}
    batch_started = _parse_buffer_time(
        state.get('batch_started'), default_time,
    )
    debounce_updated = _parse_buffer_time(
        state.get('debounce_updated'), batch_started,
    )
    return create_buffer_stage_state(batch_started, debounce_updated)


def _parse_buffer_time(value: Any, default_time: datetime) -> datetime:
    """ISO 형식의 버퍼 기준 시각을 읽고 잘못된 값은 기본값으로 대체한다."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return default_time
        if parsed.tzinfo is not None:
            return parsed.replace(tzinfo=None)
        return parsed
    return default_time


def get_buffer_deadline(
    settings: dict[str, Any],
    state: dict[str, Any],
    now: datetime | None = None,
) -> datetime:
    """한 Destination의 Batch 또는 Debounce 마감 시각을 계산한다."""
    now = now or datetime.now()
    interval = float(settings.get('interval') or 0)
    if interval <= 0:
        return now

    normalized = normalize_buffer_stage_state(state, now)
    batch_started = datetime.fromisoformat(normalized['batch_started'])
    if settings.get('strategy') == 'debounce':
        debounce_updated = datetime.fromisoformat(
            normalized['debounce_updated'],
        )
        return min(
            debounce_updated + timedelta(seconds=interval),
            batch_started + timedelta(seconds=DEBOUNCE_MAX_WAIT_SECONDS),
        )
    return batch_started + timedelta(seconds=interval)


def get_next_buffer_deadline(
    settings: list[dict[str, Any]],
    state: dict[str, Any],
    now: datetime | None = None,
) -> datetime:
    """같은 실행 계획 순서에서 다음으로 실행 가능한 동작의 마감 시각을 반환한다."""
    now = now or datetime.now()
    deadlines = [
        get_buffer_deadline(item, state, now)
        for item in settings
        if float(item.get('interval') or 0) > 0
    ]
    return min(deadlines, default=now)
