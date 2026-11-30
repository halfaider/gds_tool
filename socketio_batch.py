"""Dispatch 페이지 웹소켓 이벤트를 짧은 간격으로 모아 전송한다."""

from threading import Lock, Timer
from typing import Any

from .setup import P


_DISPATCH_SOCKET_EVENT_INTERVAL = 0.4
_DISPATCH_SOCKET_EVENTS = ('dispatch_log_updated', 'fp_item_added')
_dispatch_socket_lock = Lock()
_dispatch_socket_pending_ids: dict[str, set[int]] = {
    event_name: set() for event_name in _DISPATCH_SOCKET_EVENTS
}
_dispatch_socket_timer: Timer | None = None


def _flush_dispatch_socket_events() -> None:
    """대기 중인 이벤트 ID를 종류별로 모아 웹소켓으로 전송한다."""
    global _dispatch_socket_timer

    with _dispatch_socket_lock:
        pending_ids = {
            event_name: sorted(item_ids)
            for event_name, item_ids in _dispatch_socket_pending_ids.items()
            if item_ids
        }
        for item_ids in _dispatch_socket_pending_ids.values():
            item_ids.clear()
        _dispatch_socket_timer = None

    if not pending_ids:
        return

    try:
        module = P.logic.get_module('fp')
        page = module.get_page('dispatch') if module is not None else None
        callback = getattr(page, 'socketio_callback', None)
        if not callable(callback):
            return

        for event_name, item_ids in pending_ids.items():
            try:
                callback(event_name, {'fp_item_ids': item_ids})
            except Exception:
                P.logger.exception(
                    'Dispatch 웹소켓 변경 알림 전송 실패: event=%s',
                    event_name,
                )
    except Exception:
        P.logger.exception('Dispatch 웹소켓 변경 알림 일괄 전송 준비 실패')


def notify_dispatch_socket_event(
    event_name: str,
    fp_item_ids: Any,
) -> None:
    """허용된 Dispatch 이벤트의 항목 ID를 400ms 동안 모아 중복 없이 전송한다."""
    global _dispatch_socket_timer

    if event_name not in _dispatch_socket_pending_ids or fp_item_ids is None:
        return
    if not isinstance(fp_item_ids, (list, tuple, set)):
        fp_item_ids = [fp_item_ids]

    item_ids = set()
    for item_id in fp_item_ids:
        if item_id is None:
            continue
        try:
            item_ids.add(int(item_id))
        except (TypeError, ValueError):
            continue
    if not item_ids:
        return

    with _dispatch_socket_lock:
        _dispatch_socket_pending_ids[event_name].update(item_ids)
        if _dispatch_socket_timer is None:
            timer = Timer(
                _DISPATCH_SOCKET_EVENT_INTERVAL,
                _flush_dispatch_socket_events,
            )
            timer.daemon = True
            _dispatch_socket_timer = timer
            timer.start()
