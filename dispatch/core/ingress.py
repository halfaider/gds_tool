"""Dispatch 이벤트 접수와 수동 실행 시뮬레이션."""

import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from flask import has_app_context
from ...model import ModelFPItem
from ..persistence.models import ModelFPDestination, ModelFPDispatchGroup
from ..persistence.transaction import begin_write_transaction
from ...setup import F, P, db
from ...socketio_batch import notify_dispatch_socket_event
from ..config.conditions import ConditionEvaluator
from ..destinations.registry import get_dispatcher
from ..config.presets import get_destination_presets
from ..config.profile import resolve_destination_config
from .events import notify_dispatch_log_updated
from .queue import _enqueue_dispatch_group


def find_matching_dispatch_groups(
    item_dict: dict[str, Any], raw_data: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """그룹 조건을 평가하고 활성화된 실행 동작을 계획 순서대로 반환한다."""
    app_context = nullcontext() if has_app_context() else F.app.app_context()
    with app_context:
        groups = db.session.query(ModelFPDispatchGroup).filter(
            ModelFPDispatchGroup.enabled == True
        ).order_by(ModelFPDispatchGroup.id).all()
        group_dicts = [item.as_dict() for item in groups]
        steps_by_group = {
            item.id: db.session.query(ModelFPDestination).filter(
                ModelFPDestination.group_id == item.id,
                ModelFPDestination.enabled == True,
            ).order_by(
                ModelFPDestination.sort_order,
                ModelFPDestination.id,
            ).all()
            for item in groups
        }

    context_fields = ConditionEvaluator.extract_context_fields(item_dict, raw_data)
    matched = []
    for group_item in group_dicts:
        if not ConditionEvaluator.evaluate(group_item.get('conditions'), context_fields):
            continue
        step_rows = steps_by_group.get(group_item['id']) or []
        steps = [
            resolve_destination_config(step.as_dict(), step.profile.as_dict())
            for step in step_rows
        ]
        if steps:
            matched.append({'group': group_item, 'destinations': steps})
    return matched


@dataclass(frozen=True)
class DispatchEventResult:
    """이벤트 접수에서 매칭·등록·실패한 그룹을 구분한다."""

    matched_group_ids: tuple[int, ...]
    dispatched_group_ids: tuple[int, ...]
    failed_group_ids: tuple[int, ...]
    retry_scheduled: bool = False


_DISPATCH_INGRESS_RETRY_BASE_SECONDS = 30
_DISPATCH_INGRESS_RETRY_MAX_SECONDS = 900


def _notify_dispatch_event_change(
    fp_item_id: int, notifier: Any, message: str,
) -> None:
    """접수 결과 알림 실패가 이미 완료된 DB 처리를 되돌리지 않게 한다."""
    try:
        (notifier or notify_dispatch_log_updated)(fp_item_id)
    except Exception:
        P.logger.exception(
            '%s: fp_item_id=%s', message, fp_item_id,
        )


def _set_fp_item_dispatch_status(
    fp_item_id: int, status: str, status_notifier: Any = None,
) -> bool:
    """GDS 변경 항목의 Dispatch 접수 상태를 갱신하고 변경 여부를 반환한다."""
    if fp_item_id is None:
        return False

    with F.app.app_context():
        begin_write_transaction(db.session, ModelFPItem)
        updated = db.session.query(ModelFPItem).filter(
            ModelFPItem.id == fp_item_id,
            ModelFPItem.dispatch_status == 'PENDING',
        ).update({
            'dispatch_status': status,
            'dispatch_retry_count': 0,
            'dispatch_retry_at': None,
            'dispatch_failure_logged': False,
        }, synchronize_session=False)
        db.session.commit()

    _notify_dispatch_event_change(
        fp_item_id, status_notifier, 'Dispatch 상태 변경 알림 실패',
    )
    return updated > 0


def _schedule_fp_item_dispatch_retry(
    fp_item_id: int | None,
    status_notifier: Any = None,
    failure_logged: bool = False,
) -> datetime | None:
    """접수 실패 이벤트의 다음 재시도 시각을 지수 백오프로 영속화한다."""
    if fp_item_id is None:
        return None

    with F.app.app_context():
        begin_write_transaction(db.session, ModelFPItem)
        item = db.session.query(ModelFPItem).filter(
            ModelFPItem.id == fp_item_id,
            ModelFPItem.dispatch_status == 'PENDING',
        ).with_for_update().first()
        if item is None:
            db.session.rollback()
            return None

        retry_count = max(0, int(item.dispatch_retry_count or 0)) + 1
        wait_seconds = min(
            _DISPATCH_INGRESS_RETRY_MAX_SECONDS,
            _DISPATCH_INGRESS_RETRY_BASE_SECONDS
            * (2 ** min(retry_count - 1, 5)),
        )
        retry_at = datetime.now() + timedelta(seconds=wait_seconds)
        item.dispatch_retry_count = retry_count
        item.dispatch_retry_at = retry_at
        if failure_logged:
            item.dispatch_failure_logged = True
        db.session.commit()

    _notify_dispatch_event_change(
        fp_item_id, status_notifier, 'Dispatch 재시도 예약 알림 실패',
    )
    log_method = P.logger.warning if failure_logged else P.logger.debug
    log_method(
        'Dispatch ingress retry scheduled: fp_item_id=%s count=%s wait=%ss',
        fp_item_id, retry_count, wait_seconds,
    )
    return retry_at


def dispatch_event(
    db_item: ModelFPItem | dict[str, Any],
    raw_data: dict[str, Any] | None = None,
    *, group_matcher: Any = None, enqueue_group: Any = None,
    status_notifier: Any = None, socket_notifier: Any = None,
) -> DispatchEventResult:
    """매칭된 그룹을 대기열에 등록하고 실패 그룹은 백오프로 재접수한다.

    예상하지 못한 오류는 빈 결과로 감추지 않고 호출자에게 전달한다.
    """
    fp_item_id = (
        db_item.get('id') if isinstance(db_item, dict)
        else getattr(db_item, 'id', None)
    )
    retry_attempted = False
    retry_scheduled = False

    try:
        item_dict = (
            db_item.as_dict()
            if hasattr(db_item, 'as_dict')
            else dict(db_item)
        )
        fp_item_id = item_dict.get('id', fp_item_id)
        record_failure_logs = not bool(item_dict.get('dispatch_failure_logged'))

        find_groups = group_matcher or find_matching_dispatch_groups
        enqueue = enqueue_group or _enqueue_dispatch_group
        notify_socket = socket_notifier or notify_dispatch_socket_event
        matched_groups = find_groups(item_dict, raw_data=raw_data)
        matched_ids = tuple(int(entry['group']['id']) for entry in matched_groups)
        if not matched_groups:
            _set_fp_item_dispatch_status(
                fp_item_id, 'NO_MATCH', status_notifier,
            )
            return DispatchEventResult((), (), (), False)

        dispatched_ids = []
        failed_ids = []
        for entry in matched_groups:
            group_id = int(entry['group']['id'])
            dedupe_key = (
                f'event:{fp_item_id}:{group_id}'
                if fp_item_id is not None
                else f'event:{uuid.uuid4().hex}:{group_id}'
            )
            persisted = enqueue(
                group_id,
                fp_item_id,
                item_dict,
                raw_data,
                entry['destinations'],
                dedupe_key=dedupe_key,
                record_failure_logs=record_failure_logs,
            )
            if persisted:
                dispatched_ids.append(group_id)
            else:
                failed_ids.append(group_id)

        if failed_ids:
            retry_attempted = True
            retry_scheduled = _schedule_fp_item_dispatch_retry(
                fp_item_id,
                status_notifier,
                failure_logged=record_failure_logs,
            ) is not None
        else:
            status_changed = _set_fp_item_dispatch_status(
                fp_item_id, 'ENQUEUED', status_notifier,
            )
            if status_changed:
                try:
                    notify_socket('fp_item_added', fp_item_id)
                except Exception:
                    P.logger.exception(
                        'Dispatch 이벤트 Socket.IO 알림 실패: fp_item_id=%s',
                        fp_item_id,
                    )

        P.logger.debug(
            'Dispatch event groups: matched=%s enqueued=%s failed=%s',
            matched_ids, dispatched_ids, failed_ids,
        )
        return DispatchEventResult(
            matched_ids,
            tuple(dispatched_ids),
            tuple(failed_ids),
            retry_scheduled,
        )
    except Exception:
        if fp_item_id is not None and not retry_attempted:
            retry_attempted = True
            try:
                _schedule_fp_item_dispatch_retry(
                    fp_item_id, status_notifier,
                )
            except Exception:
                P.logger.exception(
                    'Dispatch ingress retry scheduling failed: fp_item_id=%s',
                    fp_item_id,
                )
        raise


def simulate_manual_inject(
    item_dict: dict[str, Any], raw_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """수동 주입 데이터로 실제 발송 없이 그룹 조건과 실행 동작별 설정을 확인한다."""
    matched_groups = find_matching_dispatch_groups(item_dict, raw_data)
    context = ConditionEvaluator.extract_context_fields(item_dict, raw_data)
    presets = get_destination_presets()
    results = []

    for entry in matched_groups:
        group_item = entry['group']
        step_results = []
        for destination in entry['destinations']:
            step = {
                'destination_id': destination['id'],
                'destination_name': destination['name'],
                'server_type': destination.get('server_type', 'webhook'),
                'matched': True,
                'rendered': None,
                'render_error': None,
            }
            try:
                dispatcher = get_dispatcher(destination, presets)
                step['rendered'] = dispatcher.preview(
                    destination, item_dict, raw_data or {},
                )
            except Exception as exc:
                step['render_error'] = str(exc)
            step_results.append(step)
        results.append({
            'group_id': group_item['id'],
            'group_name': group_item['name'],
            'matched': True,
            'steps': step_results,
        })

    return {'context': context, 'results': results}
