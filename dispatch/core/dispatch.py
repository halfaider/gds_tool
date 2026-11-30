"""Dispatch 이벤트 접수와 실행 모듈 연결."""

from typing import Any

from . import ingress as _ingress
from .events import notify_dispatch_log_updated
from .ingress import find_matching_dispatch_groups
from .queue import _enqueue_dispatch_group
from ...socketio_batch import notify_dispatch_socket_event


def dispatch_event(
    db_item: Any, raw_data: dict[str, Any] | None = None,
) -> list[int]:
    """이벤트 접수를 그룹 매칭과 작업 대기열에 전달한다."""
    return _ingress.dispatch_event(
        db_item,
        raw_data=raw_data,
        group_matcher=find_matching_dispatch_groups,
        enqueue_group=_enqueue_dispatch_group,
        status_notifier=notify_dispatch_log_updated,
        socket_notifier=notify_dispatch_socket_event,
    )
