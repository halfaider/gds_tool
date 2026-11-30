"""폴더 기준 Destination 이벤트 버퍼링 설정 및 큐 계산."""

from datetime import datetime, timedelta
from typing import Any


DEBOUNCE_MAX_WAIT_SECONDS = 3600


def get_buffer_settings(destination_dict: dict[str, Any]) -> dict[str, Any]:
    """Destination 설정에서 batch/debounce 전략과 대기 시간을 읽는다."""
    server_config = destination_dict.get('server_config') or {}
    raw = server_config.get('buffer') or {}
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
    """버퍼링이 활성화된 Destination 단계의 설정만 반환한다."""
    settings = [get_buffer_settings(destination) for destination in destinations]
    return [item for item in settings if item['interval'] > 0]


def get_buffer_available_time(
    settings: list[dict[str, Any]],
    batch_started: datetime,
    now: datetime,
) -> datetime:
    """설정한 Batch 또는 Debounce 전략의 flush 시각을 계산한다."""
    deadlines = []
    for item in settings:
        interval = float(item['interval'])
        if item['strategy'] == 'batch':
            deadline = batch_started + timedelta(seconds=interval)
        else:
            deadline = min(
                now + timedelta(seconds=interval),
                batch_started + timedelta(
                    seconds=DEBOUNCE_MAX_WAIT_SECONDS,
                ),
            )
        deadlines.append(deadline)
    return max(deadlines, default=now)
