"""Dispatch 이벤트와 실행 로그의 재시도 명령을 처리한다."""

import uuid
from typing import Any

from ...model import ModelFPItem
from ..persistence.models import (
    ModelFPDestination,
    ModelFPDispatchJob,
    ModelFPDispatchLog,
)
from ...setup import F, P, db
from ..persistence.transaction import begin_write_transaction
from ..core.events import notify_dispatch_log_updated
from ..core.ingress import find_matching_dispatch_groups
from ..core.queue import _enqueue_dispatch_group, _record_dispatch_failure
from .payload import parse_json_object


_MAX_BULK_EVENT_RETRY_COUNT = 100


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
            raise ValueError('이벤트 ID는 양의 정수여야 합니다.')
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


def _retry_dispatch_event(event_id: int) -> dict[str, Any]:
    """이벤트 잠금부터 모든 그룹의 재실행 등록까지 하나의 트랜잭션으로 처리한다."""
    queued_groups = []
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

            active_job = db.session.query(ModelFPDispatchJob.id).filter(
                ModelFPDispatchJob.fp_item_id == event_id,
                ModelFPDispatchJob.status.in_(('PENDING', 'RUNNING')),
            ).first()
            if active_job:
                db.session.rollback()
                return {
                    'event_id': event_id,
                    'status': 'skipped',
                    'queued_groups': 0,
                    'msg': (
                        '이미 대기 중이거나 실행 중인 Destination이 있습니다. '
                        '현재 작업이 끝난 뒤 다시 실행하세요.'
                    ),
                }

            item_data = item.as_dict()
            raw_data = item.data if isinstance(item.data, dict) else {}
            matched_groups = find_matching_dispatch_groups(item_data, raw_data)
            if not matched_groups:
                db.session.rollback()
                return {
                    'event_id': event_id,
                    'status': 'skipped',
                    'queued_groups': 0,
                    'msg': '현재 이벤트 경로 및 속성에 일치하는 활성 배포 그룹이 없습니다.',
                }

            for entry in matched_groups:
                group_id = int(entry['group']['id'])
                step_dicts = entry['destinations']
                if not step_dicts:
                    continue

                dedupe_key = (
                    f'event-retry:{event_id}:{group_id}:{uuid.uuid4().hex}'
                )
                try:
                    with db.session.begin_nested():
                        persisted = _enqueue_dispatch_group(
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

        if queued_groups or failed_groups:
            try:
                notify_dispatch_log_updated(event_id)
            except Exception:
                P.logger.exception(
                    'Dispatch retry 등록 후 이력 알림 실패: event_id=%s',
                    event_id,
                )

        for destinations, error_message in failed_entries:
            for destination in destinations:
                _record_dispatch_failure(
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

    if failed_groups:
        status = 'partial' if queued_groups else 'failed'
        message = (
            f'{len(queued_groups)}개 그룹은 등록했지만 '
            f'{len(failed_groups)}개 그룹의 재실행 등록에 실패했습니다.'
        )
    elif not queued_groups:
        status = 'skipped'
        message = '재실행할 수 있는 활성 Destination 그룹이 없습니다.'
    else:
        status = 'success'
        message = (
            f'{len(queued_groups)}개 그룹의 Destination을 '
            'DB 대기열에 다시 등록했습니다.'
        )

    return {
        'event_id': event_id,
        'status': status,
        'queued_groups': len(queued_groups),
        'msg': message,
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

        return _single_event_retry_response(_retry_dispatch_event(event_id))

    @staticmethod
    def _handle_dispatch_event_retry_bulk(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any]:
        """선택한 이벤트들을 독립적으로 재실행하고 결과를 집계한다."""
        try:
            payload = parse_json_object(
                arg1, label='배포 실행 이력 일괄 재실행 데이터',
            )
            event_ids = _parse_bulk_event_ids(payload.get('event_ids'))
        except ValueError as exc:
            return {'ret': 'warning', 'msg': str(exc)}

        results = []
        for event_id in event_ids:
            try:
                results.append(_retry_dispatch_event(event_id))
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

    @staticmethod
    def _handle_dispatch_event_action_retry(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """선택한 Destination 단계부터 후속 단계를 다시 실행하도록 등록한다."""
        try:
            payload = parse_json_object(
                arg1, label='Destination 단계 재시도 데이터',
            )
        except ValueError as exc:
            return {'ret': 'warning', 'msg': str(exc)}
        try:
            event_id = int(payload.get('event_id'))
            group_id = int(payload.get('group_id'))
            destination_id = int(payload.get('destination_id'))
        except (TypeError, ValueError, OverflowError):
            return {'ret': 'warning', 'msg': '이벤트 또는 Destination 식별자가 올바르지 않습니다.'}

        try:
            with F.app.app_context():
                begin_write_transaction(db.session, ModelFPItem)
                item = db.session.query(ModelFPItem).filter(
                    ModelFPItem.id == event_id,
                ).with_for_update().first()
                if item is None or item.dispatch_status == 'DELETED':
                    db.session.rollback()
                    return {'ret': 'warning', 'msg': 'GDS 변경 이력을 찾을 수 없습니다.'}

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
                        'msg': '선택한 Destination이 해당 그룹에 존재하지 않습니다.',
                    }

                item_data = item.as_dict()
                raw_data = item.data if isinstance(item.data, dict) else {}
                group_steps = [
                    step.as_dict()
                    for step in db.session.query(ModelFPDestination).filter(
                        ModelFPDestination.group_id == group_id,
                    ).order_by(
                        ModelFPDestination.sort_order,
                        ModelFPDestination.id,
                    ).all()
                ]
                start_index = next((
                    index for index, step in enumerate(group_steps)
                    if step['id'] == destination_id
                ), None)
                if start_index is None:
                    db.session.rollback()
                    return {
                        'ret': 'warning',
                        'msg': '그룹에서 재실행할 단계를 찾을 수 없습니다.',
                    }

                failure_steps = [
                    step
                    for index, step in enumerate(
                        group_steps[start_index:], start=start_index,
                    )
                    if index == start_index or step.get('enabled')
                ]
                persisted = _enqueue_dispatch_group(
                    group_id,
                    event_id,
                    item_data,
                    raw_data,
                    failure_steps,
                    dedupe_key=(
                        f'event-action-retry:{event_id}:{group_id}:'
                        f'{destination_id}:{uuid.uuid4().hex}'
                    ),
                    start_destination_id=destination_id,
                    force=True,
                    commit_transaction=False,
                    raise_errors=True,
                )
                if not persisted:
                    db.session.rollback()
                    return {
                        'ret': 'danger',
                        'msg': 'Destination 재실행 작업 등록에 실패했습니다.',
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
                    'Destination 단계 재실행 등록 후 이력 알림 실패: event_id=%s',
                    event_id,
                )
            return {
                'ret': 'success',
                'msg': '선택한 Destination 단계부터 후속 단계까지 다시 등록했습니다.',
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
                'msg': 'Destination 재실행 작업 등록 중 데이터베이스 오류가 발생했습니다.',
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

                destination_id = log_item.destination_id
                destination_item = db.session.query(ModelFPDestination).filter(
                    ModelFPDestination.id == destination_id,
                ).first()
                if destination_item is None:
                    db.session.rollback()
                    return {'ret': 'warning', 'msg': 'Destination 단계를 찾을 수 없습니다.'}
                if destination_item.group_id is None:
                    db.session.rollback()
                    return {'ret': 'warning', 'msg': '그룹에 속하지 않은 Destination 단계입니다.'}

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

                group_steps = [
                    step.as_dict()
                    for step in db.session.query(ModelFPDestination).filter(
                        ModelFPDestination.group_id == group_id,
                    ).order_by(
                        ModelFPDestination.sort_order,
                        ModelFPDestination.id,
                    ).all()
                ]
                start_index = next((
                    index for index, step in enumerate(group_steps)
                    if step['id'] == int(destination_id)
                ), None)
                if start_index is None:
                    db.session.rollback()
                    return {
                        'ret': 'warning',
                        'msg': '그룹에서 재실행할 단계를 찾을 수 없습니다.',
                    }
                failure_steps = [
                    step
                    for index, step in enumerate(
                        group_steps[start_index:], start=start_index,
                    )
                    if index == start_index or step.get('enabled')
                ]
                persisted = _enqueue_dispatch_group(
                    group_id,
                    fp_item_id,
                    item_override,
                    raw_override,
                    failure_steps,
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
                'msg': '현재 저장된 Destination 설정으로 선택한 단계부터 그룹의 후속 단계를 다시 등록했습니다.',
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
