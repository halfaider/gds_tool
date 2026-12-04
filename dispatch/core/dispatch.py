"""Dispatch 이벤트 접수와 실행 모듈 연결."""

from typing import Any

from . import ingress as _ingress
from .events import notify_dispatch_log_updated
from .ingress import DispatchEventResult, find_matching_dispatch_groups
from .queue import _enqueue_dispatch_group
from ...socketio_batch import notify_dispatch_socket_event


def dispatch_event(
    db_item: Any, raw_data: dict[str, Any] | None = None,
) -> DispatchEventResult:
    """이벤트 접수 결과를 그룹별 매칭·등록·실패 정보로 반환한다."""
    return _ingress.dispatch_event(
        db_item,
        raw_data=raw_data,
        group_matcher=find_matching_dispatch_groups,
        enqueue_group=_enqueue_dispatch_group,
        status_notifier=notify_dispatch_log_updated,
        socket_notifier=notify_dispatch_socket_event,
    )
