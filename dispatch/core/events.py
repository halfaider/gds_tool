"""Dispatch 이벤트 상태 변경 알림."""

from ...setup import P
from ...socketio_batch import notify_dispatch_socket_event


def notify_dispatch_log_updated(
    fp_item_ids: int | list[int] | tuple[int, ...] | set[int] | None,
) -> bool:
    """GDS 항목별 실행 상태 변경 알림 예약 성공 여부를 반환한다."""
    try:
        notify_dispatch_socket_event('dispatch_log_updated', fp_item_ids)
        return True
    except Exception:
        P.logger.exception(
            'Dispatch 상태 변경 알림 예약 실패: fp_item_ids=%s',
            fp_item_ids,
        )
        return False
