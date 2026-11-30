"""Dispatch 이벤트 상태 변경 알림."""

from ...socketio_batch import notify_dispatch_socket_event


def notify_dispatch_log_updated(
    fp_item_ids: int | list[int] | tuple[int, ...] | set[int] | None,
) -> None:
    """GDS 항목별 실행 상태 변경을 알린다."""
    notify_dispatch_socket_event('dispatch_log_updated', fp_item_ids)
