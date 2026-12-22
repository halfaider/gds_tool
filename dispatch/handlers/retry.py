"""Dispatch 이벤트와 실행 로그의 재시도 명령을 처리한다."""

import uuid
from typing import Any

from ...model import ModelFPItem
from ...setup import F, P, db
from ..core.events import notify_dispatch_log_updated
from ..core.ingress import find_matching_dispatch_groups
from ..core.queue import enqueue_dispatch_group, record_dispatch_failure
from ..domain.plan import filter_destinations_from_order
from ..domain.status import is_failed_action_status
from ..persistence.models import (
    ModelFPDestination,
    ModelFPDispatchGroup,
    ModelFPDispatchJob,
    ModelFPDispatchLog,
)
from ..persistence.transaction import begin_write_transaction
from .history_data import (
    build_dispatch_event_data,
    get_latest_failed_destination_ids,
)
from .payload import parse_json_object

_MAX_BULK_EVENT_RETRY_COUNT = 100
_MAX_RETRY_REQUEST_ID_LENGTH = 64


def _normalize_retry_request_id(value: Any) -> str:
    """클라이언트 재실행 키를 검증하고 이전 클라이언트 요청과 호환한다."""
    if (
        isinstance(value, str)
        and 1 <= len(value) <= _MAX_RETRY_REQUEST_ID_LENGTH
        and all(char in 'abcdefghijklmnopqrstuvwxyz0123456789-' for char in value)
    ):
        return value
    return uuid.uuid4().hex


def _parse_bulk_event_ids(value: Any) -> list[int]:
    """일괄 재실행 ID 목록을 검증하고 입력 순서대로 중복을 제거한다."""
    if not isinstance(value, list) or not value:
        raise ValueError('재실행할 이벤트 ID 목록이 비어 있거나 올바르지 않습니다.')
    if len(value) > _MAX_BULK_EVENT_RETRY_COUNT:
        raise ValueError(
            f'한 번에 최대 {_MAX_BULK_EVENT_RETRY_COUNT}개 이벤트까지 재실행할 수 있습니다.'
        )

    event_ids = []
    seen_ids = set()
    for raw_event_id in value:
        if isinstance(raw_event_id, bool):
            raise ValueError(  # noqa: TRY004 - API 입력 검증은 기존 ValueError 계약을 유지한다.
                '이벤트 ID는 양의 정수여야 합니다.'
            )
        if isinstance(raw_event_id, int):
            event_id = raw_event_id
        elif isinstance(raw_event_id, str) and raw_event_id.strip().isdigit():
            event_id = int(raw_event_id.strip())
        else:
            raise ValueError('이벤트 ID는 양의 정수여야 합니다.')
        if event_id <= 0:
            raise ValueError('이벤트 ID는 양의 정수여야 합니다.')
        if event_id not in seen_ids:
            seen_ids.add(event_id)
            event_ids.append(event_id)

    if not event_ids:
        raise ValueError('재실행할 이벤트 ID 목록이 비어 있습니다.')
    return event_ids


def _retry_dispatch_event(
    event_id: int, request_id: str | None = None,
) -> dict[str, Any]:
    """이벤트 잠금부터 모든 그룹의 재실행 등록까지 하나의 트랜잭션으로 처리한다."""
    request_id = _normalize_retry_request_id(request_id)
    queued_groups = []
    existing_groups = []
    failed_groups = []
    failed_entries = []
    item_data = {}
    raw_data = {}

    try:
        with F.app.app_context():
            begin_write_transaction(db.session, ModelFPItem)
            item = db.session.query(ModelFPItem).filter(
                ModelFPItem.id == event_id,
            ).with_for_update().first()
            if item is None or item.dispatch_status == 'DELETED':
                db.session.rollback()
                return {
                    'event_id': event_id,
                    'status': 'failed',
                    'queued_groups': 0,
                    'msg': 'GDS 변경 이력을 찾을 수 없습니다.',
                }

            request_prefix = f'event-retry:{event_id}:{request_id}:'
            existing_group_ids = {
                int(row[0])
                for row in db.session.query(ModelFPDispatchJob.group_id).filter(
                    ModelFPDispatchJob.dedupe_key.like(f'{request_prefix}%'),
                ).all()
            }
            existing_groups.extend(existing_group_ids)

            item_data = item.as_dict()
            raw_data = item.data if isinstance(item.data, dict) else {}
            matched_groups = find_matching_dispatch_groups(item_data, raw_data)
            if not matched_groups and not existing_group_ids:
                db.session.rollback()
                return {
                    'event_id': event_id,
                    'status': 'skipped',
                    'queued_groups': 0,
                    'msg': '현재 이벤트 경로 및 속성에 일치하는 활성 배포 그룹이 없습니다.',
                }

            # 동일 요청으로 이미 접수된 그룹은 활성 작업 검사에서 제외한다.
            active_group_ids = {
                int(row[0])
                for row in db.session.query(ModelFPDispatchJob.group_id).filter(
                    ModelFPDispatchJob.fp_item_id == event_id,
                    ModelFPDispatchJob.status.in_(('PENDING', 'RUNNING')),
                ).all()
            }
            blocking_group_ids = active_group_ids - existing_group_ids
            if blocking_group_ids:
                db.session.rollback()
                return {
                    'event_id': event_id,
                    'status': 'partial' if existing_group_ids else 'skipped',
                    'queued_groups': len(existing_group_ids),
                    'msg': (
                        '동일 요청으로 접수된 그룹은 유지했습니다. '
                        if existing_group_ids else ''
                    ) + (
                        '다른 그룹에 대기 중이거나 실행 중인 동작이 있습니다. '
                        '현재 작업이 끝난 뒤 다시 실행하세요.'
                    ),
                }

            for entry in matched_groups:
                group_id = int(entry['group']['id'])
                if group_id in existing_group_ids:
                    continue
                step_dicts = entry['destinations']
                if not step_dicts:
                    continue

                dedupe_key = f'event-retry:{event_id}:{request_id}:{group_id}'
                try:
                    with db.session.begin_nested():
                        persisted = enqueue_dispatch_group(
                            group_id,
                            event_id,
                            item_data,
                            raw_data,
                            step_dicts,
                            dedupe_key=dedupe_key,
                            force=True,
                            commit_transaction=False,
                            raise_errors=True,
                        )
                    if persisted:
                        queued_groups.append(group_id)
                    else:
                        failed_groups.append(group_id)
                        failed_entries.append((
                            step_dicts,
                            '재실행 작업 등록 함수가 작업을 등록하지 못했습니다.',
                        ))
                except Exception as exc:
                    failed_groups.append(group_id)
                    failed_entries.append((step_dicts, str(exc)))
                    P.logger.exception(
                        'Dispatch retry group registration failed: '
                        'event_id=%s group_id=%s',
                        event_id, group_id,
                    )

            if queued_groups and not failed_groups:
                item.dispatch_status = 'ENQUEUED'
                item.dispatch_retry_count = 0
                item.dispatch_retry_at = None
                item.dispatch_failure_logged = False
            db.session.commit()

        if queued_groups or existing_groups or failed_groups:
            try:
                notify_dispatch_log_updated(event_id)
            except Exception:
                P.logger.exception(
                    'Dispatch retry 등록 후 이력 알림 실패: event_id=%s',
                    event_id,
                )

        for destinations, error_message in failed_entries:
            for destination in destinations:
                record_dispatch_failure(
                    item_data, raw_data, destination, error_message,
                )

    except Exception:
        with F.app.app_context():
            db.session.rollback()
        P.logger.exception(
            'Dispatch event retry transaction failed: event_id=%s',
            event_id,
        )
        return {
            'event_id': event_id,
            'status': 'failed',
            'queued_groups': 0,
            'msg': '재실행 작업 등록 중 데이터베이스 오류가 발생했습니다.',
        }

    accepted_groups = len(queued_groups) + len(existing_groups)
    if failed_groups:
        status = 'partial' if accepted_groups else 'failed'
        message = (
            f'{accepted_groups}개 그룹은 접수되었지만 '
            f'{len(failed_groups)}개 그룹의 재실행 등록에 실패했습니다.'
        )
    elif not accepted_groups:
        status = 'skipped'
        message = '재실행할 수 있는 활성 배포 그룹이 없습니다.'
    else:
        status = 'success'
        message = (
            f'{len(queued_groups)}개 그룹의 동작을 DB 대기열에 다시 등록했습니다.'
            if queued_groups else '동일한 재실행 요청이 이미 접수되었습니다.'
        )

    return {
        'event_id': event_id,
        'status': status,
        'queued_groups': accepted_groups,
        'msg': message,
    }


def _load_event_history_context(
    event_id: int,
) -> tuple[list[Any], list[Any], dict[int, Any], dict[int, list[Any]]]:
    """이벤트 이력 계산에 필요한 Job·Log·Group·Destination을 조회한다."""
    jobs = db.session.query(ModelFPDispatchJob).filter(
        ModelFPDispatchJob.fp_item_id == event_id,
    ).order_by(ModelFPDispatchJob.id).all()
    logs = db.session.query(ModelFPDispatchLog).filter(
        ModelFPDispatchLog.fp_item_id == event_id,
    ).order_by(ModelFPDispatchLog.id).all()
    group_ids = {int(job.group_id) for job in jobs}
    logged_destination_ids = {
        int(log_item.destination_id)
        for log_item in logs
        if log_item.destination_id is not None
    }
    if logged_destination_ids:
        legacy_destinations = db.session.query(ModelFPDestination).filter(
            ModelFPDestination.id.in_(logged_destination_ids),
        ).all()
        group_ids.update(
            int(destination.group_id)
            for destination in legacy_destinations
            if destination.group_id is not None
        )
    if not group_ids:
        return jobs, logs, {}, {}

    groups_by_id = {
        group.id: group
        for group in db.session.query(ModelFPDispatchGroup).filter(
            ModelFPDispatchGroup.id.in_(group_ids),
        ).all()
    }
    destinations_by_group = {}
    destinations = db.session.query(ModelFPDestination).filter(
        ModelFPDestination.group_id.in_(group_ids),
    ).order_by(
        ModelFPDestination.group_id,
        ModelFPDestination.sort_order,
        ModelFPDestination.id,
    ).all()
    for destination in destinations:
        destinations_by_group.setdefault(destination.group_id, []).append(
            destination,
        )
    return jobs, logs, groups_by_id, destinations_by_group


def _get_event_failed_destination_ids(
    item: ModelFPItem,
) -> dict[int, list[int]]:
    """이벤트 상세 이력의 공통 상태 판정으로 현재 실패 동작을 구한다."""
    context = _load_event_history_context(int(item.id))
    event_data = build_dispatch_event_data(
        item,
        *context,
        include_details=False,
    )
    return get_latest_failed_destination_ids(event_data)


def _has_active_group_job(event_id: int, group_id: int) -> bool:
    """이벤트의 특정 그룹에 대기 또는 실행 중인 Job이 있는지 확인한다."""
    return db.session.query(ModelFPDispatchJob.id).filter(
        ModelFPDispatchJob.fp_item_id == event_id,
        ModelFPDispatchJob.group_id == group_id,
        ModelFPDispatchJob.status.in_(('PENDING', 'RUNNING')),
    ).first() is not None


def _get_active_group_destination(
    group_id: int,
    destination_id: int,
    item_data: dict[str, Any],
    raw_data: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """현재 활성 조건에 일치하는 그룹과 실행 동작 설정을 찾는다."""
    for entry in find_matching_dispatch_groups(item_data, raw_data):
        if int(entry['group']['id']) != int(group_id):
            continue
        destinations = entry['destinations']
        if any(int(item['id']) == int(destination_id) for item in destinations):
            return entry['group'], destinations
    return None


def _enqueue_failed_destination_steps(
    event_id: int,
    group_id: int,
    failed_steps: list[dict[str, Any]],
    item_data: dict[str, Any],
    raw_data: dict[str, Any],
    failed_destination_ids: list[int],
    request_id: str,
) -> tuple[str, int]:
    """실패한 Destination 스냅샷만 새 Job으로 등록한다."""
    try:
        with db.session.begin_nested():
            persisted = enqueue_dispatch_group(
                group_id,
                event_id,
                item_data,
                raw_data,
                failed_steps,
                dedupe_key=(
                    f'event-failed-retry:{event_id}:{request_id}:{group_id}'
                ),
                force=True,
                commit_transaction=False,
                raise_errors=True,
            )
        return ('queued', len(failed_steps)) if persisted else ('failed', 0)
    except Exception:
        P.logger.exception(
            'Dispatch failed-action retry registration failed: '
            'event_id=%s group_id=%s destination_ids=%s',
            event_id, group_id, failed_destination_ids,
        )
        return 'failed', 0


def _register_failed_destination_group(
    event_id: int,
    group_id: int,
    entry: dict[str, Any] | None,
    failed_destination_ids: list[int],
    item_data: dict[str, Any],
    raw_data: dict[str, Any],
    request_id: str,
) -> tuple[str, int]:
    """활성 그룹에서 실패한 Destination만 새 Job으로 등록한다."""
    dedupe_key = f'event-failed-retry:{event_id}:{request_id}:{group_id}'
    existing_job = db.session.query(ModelFPDispatchJob.id).filter(
        ModelFPDispatchJob.dedupe_key == dedupe_key,
    ).first()
    if existing_job:
        return 'existing', 0

    if entry is None:
        return 'skipped', 0

    failed_ids = set(failed_destination_ids)
    failed_steps = [
        step for step in entry['destinations']
        if int(step.get('id') or 0) in failed_ids
    ]
    if not failed_steps or _has_active_group_job(event_id, group_id):
        return 'skipped', 0

    return _enqueue_failed_destination_steps(
        event_id,
        group_id,
        failed_steps,
        item_data,
        raw_data,
        failed_destination_ids,
        request_id,
    )


def _register_failed_destination_groups(
    event_id: int,
    failed_by_group: dict[int, list[int]],
    item_data: dict[str, Any],
    raw_data: dict[str, Any],
    request_id: str,
) -> dict[str, Any]:
    """현재 활성 조건에 맞는 그룹별 실패 Destination을 대기열에 등록한다."""
    matched_groups = find_matching_dispatch_groups(item_data, raw_data)
    matched_by_id = {
        int(entry['group']['id']): entry
        for entry in matched_groups
    }
    result = {
        'queued_groups': [],
        'existing_groups': [],
        'skipped_groups': [],
        'failed_groups': [],
        'queued_destinations': 0,
    }
    for group_id, failed_destination_ids in failed_by_group.items():
        status, destination_count = _register_failed_destination_group(
            event_id,
            group_id,
            matched_by_id.get(group_id),
            failed_destination_ids,
            item_data,
            raw_data,
            request_id,
        )
        if status == 'queued':
            result['queued_groups'].append(group_id)
            result['queued_destinations'] += destination_count
        elif status == 'existing':
            result['existing_groups'].append(group_id)
        elif status == 'skipped':
            result['skipped_groups'].append(group_id)
        else:
            result['failed_groups'].append(group_id)
    return result


def _build_failed_retry_result(
    event_id: int,
    result: dict[str, Any],
) -> dict[str, Any]:
    """실패 Destination 재실행 등록 결과에 상태와 안내 문구를 추가한다."""
    queued_groups = result['queued_groups']
    existing_groups = result['existing_groups']
    skipped_groups = result['skipped_groups']
    failed_groups = result['failed_groups']
    queued_destinations = result['queued_destinations']

    accepted_groups = len(queued_groups) + len(existing_groups)
    if accepted_groups:
        status = 'partial' if skipped_groups or failed_groups else 'success'
        message = (
            f'{queued_destinations}개 실패 동작을 '
            f'{len(queued_groups)}개 그룹에 재등록했습니다.'
            if queued_groups else '동일한 실패 동작 재실행 요청이 이미 접수되었습니다.'
        )
        if skipped_groups:
            message += f' {len(skipped_groups)}개 그룹은 건너뛰었습니다.'
        if failed_groups:
            message += f' {len(failed_groups)}개 그룹 등록에 실패했습니다.'
    elif failed_groups:
        status = 'failed'
        message = f'{len(failed_groups)}개 그룹의 실패 동작 재등록에 실패했습니다.'
    else:
        status = 'skipped'
        message = '실패한 Destination이 속한 활성 그룹 또는 재실행 가능한 동작이 없습니다.'

    return {
        'event_id': event_id,
        'status': status,
        'queued_groups': accepted_groups,
        'queued_destinations': queued_destinations,
        'skipped_groups': len(skipped_groups),
        'failed_groups': len(failed_groups),
        'msg': message,
    }


def _retry_failed_dispatch_event(
    event_id: int, request_id: str | None = None,
) -> dict[str, Any]:
    """선택 이벤트의 최신 실패 Destination만 그룹별 새 Job으로 등록한다."""
    request_id = _normalize_retry_request_id(request_id)
    result = {
        'queued_groups': [],
        'skipped_groups': [],
        'failed_groups': [],
        'queued_destinations': 0,
    }

    try:
        with F.app.app_context():
            begin_write_transaction(db.session, ModelFPItem)
            item = db.session.query(ModelFPItem).filter(
                ModelFPItem.id == event_id,
            ).with_for_update().first()
            if item is None or item.dispatch_status == 'DELETED':
                db.session.rollback()
                return {
                    'event_id': event_id,
                    'status': 'failed',
                    'queued_groups': 0,
                    'queued_destinations': 0,
                    'msg': 'GDS 변경 이력을 찾을 수 없습니다.',
                }

            request_prefix = f'event-failed-retry:{event_id}:{request_id}:'
            existing_group_ids = {
                int(row[0])
                for row in db.session.query(ModelFPDispatchJob.group_id).filter(
                    ModelFPDispatchJob.dedupe_key.like(f'{request_prefix}%'),
                ).all()
            }
            failed_by_group = _get_event_failed_destination_ids(item)
            pending_failed_by_group = {
                group_id: destination_ids
                for group_id, destination_ids in failed_by_group.items()
                if group_id not in existing_group_ids
            }
            if not pending_failed_by_group and not existing_group_ids:
                db.session.rollback()
                return {
                    'event_id': event_id,
                    'status': 'skipped',
                    'queued_groups': 0,
                    'queued_destinations': 0,
                    'msg': '현재 재실행할 수 있는 실패 Destination이 없습니다.',
                }

            item_data = item.as_dict()
            raw_data = item.data if isinstance(item.data, dict) else {}
            result = _register_failed_destination_groups(
                event_id,
                pending_failed_by_group,
                item_data,
                raw_data,
                request_id,
            )
            result['existing_groups'].extend(existing_group_ids)

            if result['queued_groups'] and not result['failed_groups']:
                item.dispatch_status = 'ENQUEUED'
                item.dispatch_retry_count = 0
                item.dispatch_retry_at = None
                item.dispatch_failure_logged = False
            db.session.commit()

        if (result['queued_groups'] or result['existing_groups']
                or result['failed_groups']):
            try:
                notify_dispatch_log_updated(event_id)
            except Exception:
                P.logger.exception(
                    'Dispatch failed-action retry registration notification failed: '
                    'event_id=%s',
                    event_id,
                )
    except Exception:
        with F.app.app_context():
            db.session.rollback()
        P.logger.exception(
            'Dispatch failed-action retry transaction failed: event_id=%s',
            event_id,
        )
        return {
            'event_id': event_id,
            'status': 'failed',
            'queued_groups': 0,
            'queued_destinations': 0,
            'msg': '실패 동작 재실행 작업 등록 중 데이터베이스 오류가 발생했습니다.',
        }

    return _build_failed_retry_result(event_id, result)


def _bulk_event_retry_response(
    arg1: Any,
    label: str,
    retry_event: Any,
) -> dict[str, Any]:
    """이벤트별 재실행 함수를 실행하고 일괄 결과를 집계한다."""
    try:
        payload = parse_json_object(arg1, label=label)
        event_ids = _parse_bulk_event_ids(payload.get('event_ids'))
        raw_request_ids = payload.get('request_ids')
        if isinstance(raw_request_ids, dict):
            request_ids = {
                event_id: _normalize_retry_request_id(
                    raw_request_ids.get(str(event_id)),
                )
                for event_id in event_ids
            }
        else:
            # 이전 화면이 사용하는 단일 요청 ID 형식도 처리한다.
            shared_request_id = _normalize_retry_request_id(
                payload.get('request_id'),
            )
            request_ids = {
                event_id: shared_request_id for event_id in event_ids
            }
    except ValueError as exc:
        return {'ret': 'warning', 'msg': str(exc)}

    results = []
    for event_id in event_ids:
        try:
            results.append(retry_event(event_id, request_ids[event_id]))
        except Exception:
            with F.app.app_context():
                db.session.rollback()
            P.logger.exception(
                'Dispatch bulk retry failed: event_id=%s', event_id,
            )
            results.append({
                'event_id': event_id,
                'status': 'failed',
                'queued_groups': 0,
                'msg': '재실행 작업 등록 중 예기치 않은 오류가 발생했습니다.',
            })

    return _aggregate_bulk_event_retry_results(event_ids, results)


def _aggregate_bulk_event_retry_results(
    event_ids: list[int],
    results: list[dict[str, Any]],
) -> dict[str, Any]:
    """이벤트별 재실행 결과를 공통 일괄 응답으로 집계한다."""
    counts = {
        status: sum(
            1 for result in results if result['status'] == status
        )
        for status in ('success', 'skipped', 'partial', 'failed')
    }
    if counts['failed'] and not counts['success'] and not counts['partial']:
        response_status = 'danger'
    elif counts['partial'] or counts['failed'] or counts['skipped']:
        response_status = 'warning'
    else:
        response_status = 'success'

    message = (
        f'{len(event_ids)}개 이벤트 중 '
        f'{counts["success"]}개 등록, '
        f'{counts["partial"]}개 부분 등록, '
        f'{counts["skipped"]}개 건너뜀, '
        f'{counts["failed"]}개 실패'
    )
    return {
        'ret': response_status,
        'msg': message,
        'requested': len(event_ids),
        'queued': counts['success'],
        'partial': counts['partial'],
        'skipped': counts['skipped'],
        'failed': counts['failed'],
        'results': results,
    }


def _single_event_retry_response(result: dict[str, Any]) -> dict[str, Any]:
    """공통 재실행 결과를 기존 단건 명령의 응답 형식으로 변환한다."""
    status_to_ret = {
        'success': 'success',
        'skipped': 'warning',
        'partial': 'warning',
        'failed': 'danger',
    }
    return {
        'ret': status_to_ret.get(result['status'], 'danger'),
        'msg': result['msg'],
    }


class DispatchRetryHandlerMixin:
    """이벤트 및 Destination 재시도 명령을 제공한다."""

    @staticmethod
    def _handle_dispatch_event_retry(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """GDS 변경 이벤트의 Destination 그룹들을 다시 실행하도록 등록한다."""
        try:
            event_id = int(arg1)
        except (TypeError, ValueError):
            return {'ret': 'warning', 'msg': 'GDS 변경 이벤트 ID가 올바르지 않습니다.'}

        return _single_event_retry_response(
            _retry_dispatch_event(event_id, _normalize_retry_request_id(arg2)),
        )

    @staticmethod
    def _handle_dispatch_event_retry_bulk(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any]:
        """선택한 이벤트들을 전체 실행 계획으로 다시 등록하고 결과를 집계한다."""
        return _bulk_event_retry_response(
            arg1,
            '배포 실행 이력 일괄 재실행 데이터',
            _retry_dispatch_event,
        )

    @staticmethod
    def _handle_dispatch_event_retry_failed_bulk(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any]:
        """선택한 이벤트의 최신 실패 Destination만 재실행하고 결과를 집계한다."""
        return _bulk_event_retry_response(
            arg1,
            '배포 실행 이력 실패 재실행 데이터',
            _retry_failed_dispatch_event,
        )

    @staticmethod
    def _handle_dispatch_event_action_retry(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """선택한 실행 동작 하나만 다시 실행하도록 등록한다."""
        try:
            payload = parse_json_object(
                arg1, label='실행 동작 재시도 데이터',
            )
        except ValueError as exc:
            return {'ret': 'warning', 'msg': str(exc)}
        try:
            event_id = int(payload.get('event_id'))
            group_id = int(payload.get('group_id'))
            destination_id = int(payload.get('destination_id'))
        except (TypeError, ValueError, OverflowError):
            return {'ret': 'warning', 'msg': '이벤트 또는 실행 동작 식별자가 올바르지 않습니다.'}

        try:
            with F.app.app_context():
                begin_write_transaction(db.session, ModelFPItem)
                item = db.session.query(ModelFPItem).filter(
                    ModelFPItem.id == event_id,
                ).with_for_update().first()
                if item is None or item.dispatch_status == 'DELETED':
                    db.session.rollback()
                    return {'ret': 'warning', 'msg': 'GDS 변경 이력을 찾을 수 없습니다.'}

                request_id = _normalize_retry_request_id(
                    payload.get('request_id'),
                )
                dedupe_key = (
                    f'event-action-retry:{event_id}:{group_id}:'
                    f'{destination_id}:{request_id}'
                )
                existing_retry = db.session.query(ModelFPDispatchJob.id).filter(
                    ModelFPDispatchJob.dedupe_key == dedupe_key,
                ).first()
                if existing_retry:
                    db.session.rollback()
                    return {
                        'ret': 'success',
                        'msg': '동일한 실행 동작 재실행 요청이 이미 접수되었습니다.',
                    }

                active_job = db.session.query(ModelFPDispatchJob.id).filter(
                    ModelFPDispatchJob.fp_item_id == event_id,
                    ModelFPDispatchJob.group_id == group_id,
                    ModelFPDispatchJob.status.in_(('PENDING', 'RUNNING')),
                ).first()
                if active_job:
                    db.session.rollback()
                    return {
                        'ret': 'warning',
                        'msg': '해당 그룹에 대기 중이거나 실행 중인 작업이 있습니다.',
                    }

                destination = db.session.query(ModelFPDestination).filter(
                    ModelFPDestination.id == destination_id,
                ).first()
                if destination is None or destination.group_id != group_id:
                    db.session.rollback()
                    return {
                        'ret': 'warning',
                        'msg': '선택한 실행 동작이 해당 그룹에 존재하지 않습니다.',
                    }

                item_data = item.as_dict()
                raw_data = item.data if isinstance(item.data, dict) else {}
                failed_destination_ids = _get_event_failed_destination_ids(
                    item,
                ).get(group_id, [])
                if destination_id not in failed_destination_ids:
                    db.session.rollback()
                    return {
                        'ret': 'warning',
                        'msg': '현재 최신 실행 결과가 실패인 동작만 재실행할 수 있습니다.',
                    }

                active_entry = _get_active_group_destination(
                    group_id, destination_id, item_data, raw_data,
                )
                if active_entry is None:
                    db.session.rollback()
                    return {
                        'ret': 'warning',
                        'msg': '현재 활성 상태이며 이벤트 조건에 일치하는 그룹의 실행 동작만 재실행할 수 있습니다.',
                    }

                # 단건 재실행은 병렬 순서나 후속 순서로 확장하지 않는다.
                active_destination = next(
                    step for step in active_entry[1]
                    if int(step['id']) == destination_id
                )
                retry_destinations = [active_destination]
                persisted = enqueue_dispatch_group(
                    group_id,
                    event_id,
                    item_data,
                    raw_data,
                    retry_destinations,
                    dedupe_key=dedupe_key,
                    start_destination_id=destination_id,
                    force=True,
                    commit_transaction=False,
                    raise_errors=True,
                )
                if not persisted:
                    db.session.rollback()
                    return {
                        'ret': 'danger',
                        'msg': '실행 동작 재실행 작업 등록에 실패했습니다.',
                    }

                item.dispatch_status = 'ENQUEUED'
                item.dispatch_retry_count = 0
                item.dispatch_retry_at = None
                item.dispatch_failure_logged = False
                db.session.commit()

            try:
                notify_dispatch_log_updated(event_id)
            except Exception:
                P.logger.exception(
                    'Destination 실행 동작 재실행 등록 후 이력 알림 실패: event_id=%s',
                    event_id,
                )
            return {
                'ret': 'success',
                'msg': '선택한 실행 동작만 다시 등록했습니다.',
            }
        except Exception:
            with F.app.app_context():
                db.session.rollback()
            P.logger.exception(
                'Dispatch action retry transaction failed: event_id=%s '
                'group_id=%s destination_id=%s',
                event_id, group_id, destination_id,
            )
            return {
                'ret': 'danger',
                'msg': '실행 동작 재실행 작업 등록 중 데이터베이스 오류가 발생했습니다.'
            }

    @staticmethod
    def _handle_dispatch_log_retry(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """로그 스냅샷을 현재 Destination 설정으로 재실행하고 중복 작업을 방지한다."""
        try:
            log_id = int(arg1)
        except (TypeError, ValueError):
            return {'ret': 'warning', 'msg': '로그 ID가 올바르지 않습니다.'}

        dedupe_key = f'dispatch-log-retry:{log_id}'
        fp_item_id = None
        try:
            with F.app.app_context():
                begin_write_transaction(db.session, ModelFPItem)
                log_item = db.session.query(ModelFPDispatchLog).filter(
                    ModelFPDispatchLog.id == log_id
                ).with_for_update().first()
                if log_item is None:
                    db.session.rollback()
                    return {'ret': 'warning', 'msg': '로그를 찾을 수 없습니다.'}
                if not is_failed_action_status(
                    str(log_item.status or 'ERROR').upper(),
                ):
                    db.session.rollback()
                    return {
                        'ret': 'warning',
                        'msg': '실패 상태의 실행 로그만 재실행할 수 있습니다.',
                    }

                destination_id = log_item.destination_id
                destination_item = db.session.query(ModelFPDestination).filter(
                    ModelFPDestination.id == destination_id,
                ).first()
                if destination_item is None:
                    db.session.rollback()
                    return {'ret': 'warning', 'msg': '실행 동작을 찾을 수 없습니다.'}
                if destination_item.group_id is None:
                    db.session.rollback()
                    return {'ret': 'warning', 'msg': '그룹에 속하지 않은 실행 동작입니다.'}

                context_data = log_item.context_data
                fp_item_id = log_item.fp_item_id
                fp_item = None
                if fp_item_id is not None:
                    # 로그에 저장된 스냅샷을 사용하더라도 원본 이벤트 잠금을 유지한다.
                    fp_item = db.session.query(ModelFPItem).filter(
                        ModelFPItem.id == fp_item_id,
                    ).with_for_update().first()
                    if fp_item is None:
                        db.session.rollback()
                        return {
                            'ret': 'warning',
                            'msg': '연결된 GDS 변경 이벤트가 없어 재실행할 수 없습니다.',
                        }
                    if fp_item.dispatch_status == 'DELETED':
                        db.session.rollback()
                        return {
                            'ret': 'warning',
                            'msg': '삭제된 GDS 변경 이벤트는 재실행할 수 없습니다.',
                        }

                has_saved_snapshot = (
                    isinstance(context_data, dict)
                    and isinstance(context_data.get('item'), dict)
                    and isinstance(context_data.get('raw'), dict)
                )
                if has_saved_snapshot:
                    # 기존 로그와 DB에 저장되지 않은 수동 실행 로그는 당시 스냅샷을 사용한다.
                    item_override = context_data['item']
                    raw_override = context_data['raw']
                elif fp_item is not None:
                    item_override = fp_item.as_dict()
                    raw_override = fp_item.data if isinstance(fp_item.data, dict) else {}
                    if (
                        isinstance(context_data, dict)
                        and context_data.get('local_path')
                        and not item_override.get('local_path')
                    ):
                        item_override['local_path'] = context_data['local_path']
                else:
                    db.session.rollback()
                    return {
                        'ret': 'warning',
                        'msg': '이 로그에는 재실행에 필요한 이벤트 스냅샷이 없습니다.',
                    }

                group_id = destination_item.group_id
                if fp_item is not None:
                    latest_failed_ids = _get_event_failed_destination_ids(
                        fp_item,
                    ).get(group_id, [])
                    if int(destination_id) not in latest_failed_ids:
                        db.session.rollback()
                        return {
                            'ret': 'warning',
                            'msg': '이 로그 이후 최신 실행 결과가 성공했거나 더 이상 실패 동작이 아닙니다.',
                        }

                active_entry = _get_active_group_destination(
                    group_id,
                    int(destination_id),
                    item_override,
                    raw_override,
                )
                if active_entry is None:
                    db.session.rollback()
                    return {
                        'ret': 'warning',
                        'msg': '현재 활성 상태이며 이벤트 조건에 일치하는 그룹의 실행 동작만 재실행할 수 있습니다.',
                    }

                # 같은 로그 ID로 중복 요청하는 경우, 완료된 재실행도 다시 접수하지 않는다.
                existing_retry = db.session.query(ModelFPDispatchJob.id).filter(
                    ModelFPDispatchJob.dedupe_key == dedupe_key
                ).first()
                if existing_retry:
                    db.session.rollback()
                    return {
                        'ret': 'warning',
                        'msg': '이 로그는 이미 재실행에 사용되었습니다. 가장 최근 실행 이력에서 다시 시도하세요.',
                    }

                active_query = db.session.query(ModelFPDispatchJob.id).filter(
                    ModelFPDispatchJob.group_id == group_id,
                    ModelFPDispatchJob.status.in_(('PENDING', 'RUNNING')),
                )
                if fp_item_id is not None:
                    active_query = active_query.filter(
                        ModelFPDispatchJob.fp_item_id == fp_item_id
                    )
                    if active_query.first():
                        db.session.rollback()
                        return {
                            'ret': 'warning',
                            'msg': '같은 이벤트의 해당 그룹에 대기 중이거나 실행 중인 작업이 있습니다.',
                        }
                else:
                    # DB에 저장되지 않은 수동 실행 로그는 이벤트 스냅샷으로 식별한다.
                    active_jobs = db.session.query(ModelFPDispatchJob).filter(
                        ModelFPDispatchJob.group_id == group_id,
                        ModelFPDispatchJob.fp_item_id.is_(None),
                        ModelFPDispatchJob.status.in_(('PENDING', 'RUNNING')),
                    ).all()
                    if any(
                        job.item_data == item_override and job.raw_data == raw_override
                        for job in active_jobs
                    ):
                        db.session.rollback()
                        return {
                            'ret': 'warning',
                            'msg': '같은 수동 이벤트의 해당 그룹에 대기 중이거나 실행 중인 작업이 있습니다.',
                        }

                group_destinations = active_entry[1]
                start_index = next((
                    index
                    for index, group_destination in enumerate(group_destinations)
                    if group_destination['id'] == int(destination_id)
                ), None)
                if start_index is None:
                    db.session.rollback()
                    return {
                        'ret': 'warning',
                        'msg': '실행 계획에서 재실행할 동작을 찾을 수 없습니다.',
                    }
                retry_destinations = filter_destinations_from_order(
                    group_destinations, int(destination_id),
                )
                persisted = enqueue_dispatch_group(
                    group_id,
                    fp_item_id,
                    item_override,
                    raw_override,
                    retry_destinations,
                    dedupe_key=dedupe_key,
                    start_destination_id=destination_id,
                    force=True,
                    commit_transaction=False,
                    raise_errors=True,
                )
                if not persisted:
                    db.session.rollback()
                    return {
                        'ret': 'danger',
                        'msg': 'DB 작업 대기열에 재실행 작업을 등록하지 못했습니다. 실패 이력을 확인하세요.',
                    }
                db.session.commit()

            try:
                notify_dispatch_log_updated(fp_item_id)
            except Exception:
                P.logger.exception(
                    '로그 재실행 등록 후 이력 알림 실패: log_id=%s',
                    log_id,
                )
            return {
                'ret': 'success',
                'msg': '현재 저장된 실행 계획으로 선택한 동작과 후속 순서의 동작을 다시 등록했습니다.',
            }
        except Exception:
            with F.app.app_context():
                db.session.rollback()
            P.logger.exception(
                'Dispatch log retry transaction failed: log_id=%s',
                log_id,
            )
            return {
                'ret': 'danger',
                'msg': '실행 이력 재실행 작업 등록 중 데이터베이스 오류가 발생했습니다.',
            }
