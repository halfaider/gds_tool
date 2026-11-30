"""Dispatch 이벤트 접수와 수동 실행 시뮬레이션."""

import uuid
from typing import Any

from ...model import ModelFPItem
from ..persistence.models import ModelFPDestination, ModelFPDispatchGroup
from ...setup import F, P, db
from ...socketio_batch import notify_dispatch_socket_event
from ..config.conditions import ConditionEvaluator
from ..destinations.registry import get_dispatcher
from ..config.presets import get_destination_presets
from .events import notify_dispatch_log_updated
from .queue import _enqueue_dispatch_group


def find_matching_dispatch_groups(
    item_dict: dict[str, Any], raw_data: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """그룹 조건을 평가하고 활성화된 내부 단계를 등록 순서대로 반환한다."""
    with F.app.app_context():
        groups = ModelFPDispatchGroup.get_enabled_list()
        group_dicts = [item.as_dict() for item in groups]
        steps_by_group = {
            item.id: [
                step.as_dict()
                for step in ModelFPDestination.get_by_group(
                    item.id, enabled_only=True,
                )
            ]
            for item in groups
        }

    context = ConditionEvaluator.extract_context_fields(item_dict, raw_data)
    matched = []
    for group_item in group_dicts:
        if not ConditionEvaluator.evaluate(group_item.get('conditions'), context):
            continue
        steps = steps_by_group.get(group_item['id']) or []
        if steps:
            matched.append({'group': group_item, 'destinations': steps})
    return matched


def _set_fp_item_dispatch_status(
    fp_item_id: int, status: str, status_notifier: Any = None,
) -> bool:
    """GDS 변경 항목의 Dispatch 접수 상태를 갱신하고 변경 여부를 반환한다."""
    if fp_item_id is None:
        return False
    with F.app.app_context():
        updated = db.session.query(ModelFPItem).filter(
            ModelFPItem.id == fp_item_id,
            ModelFPItem.dispatch_status == 'PENDING',
        ).update({'dispatch_status': status}, synchronize_session=False)
        db.session.commit()
    notify = status_notifier or notify_dispatch_log_updated
    notify(fp_item_id)
    return updated > 0


def dispatch_event(
    db_item: ModelFPItem, raw_data: dict[str, Any] | None = None,
    *, group_matcher: Any = None, enqueue_group: Any = None,
    status_notifier: Any = None, socket_notifier: Any = None,
) -> list[int]:
    """매칭된 그룹을 DB 대기열에 영속 등록한다."""
    try:
        item_dict = db_item.as_dict() if hasattr(db_item, 'as_dict') else dict(db_item)
        fp_item_id = item_dict.get('id')
        find_groups = group_matcher or find_matching_dispatch_groups
        enqueue = enqueue_group or _enqueue_dispatch_group
        notify_socket = socket_notifier or notify_dispatch_socket_event
        matched_groups = find_groups(item_dict, raw_data=raw_data)
        if not matched_groups:
            _set_fp_item_dispatch_status(
                fp_item_id, 'NO_MATCH', status_notifier,
            )
            return []

        dispatched_ids = []
        all_persisted = True
        for entry in matched_groups:
            group_id = entry['group']['id']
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
            )
            if persisted:
                dispatched_ids.append(group_id)
            else:
                all_persisted = False

        if all_persisted:
            status_changed = _set_fp_item_dispatch_status(
                fp_item_id, 'ENQUEUED', status_notifier,
            )
            if status_changed:
                notify_socket('fp_item_added', fp_item_id)

        P.logger.debug(
            'Enqueued %s groups: %s', len(dispatched_ids), dispatched_ids,
        )
        return dispatched_ids
    except Exception:
        P.logger.exception('Destination dispatch failed')
        return []


def simulate_manual_inject(
    item_dict: dict[str, Any], raw_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """수동 주입 데이터에 대해 실제 발송 없이 그룹 조건과 단계별 설정을 확인한다."""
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
