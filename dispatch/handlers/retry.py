"""Dispatch 이벤트와 실행 로그의 재시도 명령을 처리한다."""

import uuid
from typing import Any

from ...model import ModelFPItem
from ..persistence.models import (
    ModelFPDestination,
    ModelFPDispatchJob,
    ModelFPDispatchLog,
)
from ...setup import F, db
from ..core.ingress import find_matching_dispatch_groups
from ..core.queue import _enqueue_dispatch_group
from .payload import parse_json_object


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
            return {'ret': 'error', 'msg': 'GDS 변경 이벤트 ID가 올바르지 않습니다.'}

        with F.app.app_context():
            item = ModelFPItem.get_by_id(event_id)
            if item is None or item.dispatch_status == 'DELETED':
                return {'ret': 'error', 'msg': 'GDS 변경 이력을 찾을 수 없습니다.'}
            active_job = db.session.query(ModelFPDispatchJob.id).filter(
                ModelFPDispatchJob.fp_item_id == event_id,
                ModelFPDispatchJob.status.in_(('PENDING', 'RUNNING')),
            ).first()
            if active_job:
                return {'ret': 'warning', 'msg': '이미 대기 중이거나 실행 중인 Destination이 있습니다. 현재 작업이 끝난 뒤 다시 실행하세요.'}
            item_data = item.as_dict()
            raw_data = item.data if isinstance(item.data, dict) else {}

        # 재실행은 과거 실행 그룹이 아니라 현재 이벤트와 그룹 조건을 기준으로 판단한다.
        matched_groups = find_matching_dispatch_groups(item_data, raw_data)
        if not matched_groups:
            return {
                'ret': 'warning',
                'msg': '현재 이벤트 경로 및 속성에 일치하는 활성 배포 그룹이 없습니다.',
            }

        queued = []
        failed = []
        for entry in matched_groups:
            group_id = entry['group']['id']
            step_dicts = entry['destinations']
            if not step_dicts:
                continue
            dedupe_key = f'event-retry:{event_id}:{group_id}:{uuid.uuid4().hex}'
            if _enqueue_dispatch_group(
                group_id,
                event_id,
                item_data,
                raw_data,
                step_dicts,
                dedupe_key=dedupe_key,
                force=True,
            ):
                queued.append(group_id)
            else:
                failed.append(group_id)

        if failed:
            return {
                'ret': 'error',
                'msg': f'{len(queued)}개 그룹은 등록했지만 {len(failed)}개 그룹의 재실행 등록에 실패했습니다.',
            }
        if not queued:
            return {'ret': 'error', 'msg': '재실행할 수 있는 활성 Destination 그룹이 없습니다.'}
        with F.app.app_context():
            db.session.query(ModelFPItem).filter(
                ModelFPItem.id == event_id
            ).update({
                'dispatch_status': 'ENQUEUED',
                'dispatch_retry_count': 0,
                'dispatch_retry_at': None,
                'dispatch_failure_logged': False,
            }, synchronize_session=False)
            db.session.commit()
        return {
            'ret': 'success',
            'msg': f'{len(queued)}개 그룹의 Destination을 DB 대기열에 다시 등록했습니다.',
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
            return {'ret': 'error', 'msg': str(exc)}
        try:
            event_id = int(payload.get('event_id'))
            group_id = int(payload.get('group_id'))
            destination_id = int(payload.get('destination_id'))
        except (TypeError, ValueError, OverflowError):
            return {'ret': 'error', 'msg': '이벤트 또는 Destination 식별자가 올바르지 않습니다.'}

        with F.app.app_context():
            item = ModelFPItem.get_by_id(event_id)
            if item is None or item.dispatch_status == 'DELETED':
                return {'ret': 'error', 'msg': 'GDS 변경 이력을 찾을 수 없습니다.'}
            active_job = db.session.query(ModelFPDispatchJob.id).filter(
                ModelFPDispatchJob.fp_item_id == event_id,
                ModelFPDispatchJob.group_id == group_id,
                ModelFPDispatchJob.status.in_(('PENDING', 'RUNNING')),
            ).first()
            if active_job:
                return {'ret': 'error', 'msg': '해당 그룹에 대기 중이거나 실행 중인 작업이 있습니다.'}
            destination = ModelFPDestination.get_by_id(destination_id)
            if destination is None or destination.group_id != group_id:
                return {'ret': 'error', 'msg': '선택한 Destination이 해당 그룹에 존재하지 않습니다.'}
            item_data = item.as_dict()
            raw_data = item.data if isinstance(item.data, dict) else {}
            group_steps = [
                step.as_dict() for step in ModelFPDestination.get_by_group(group_id)
            ]

        start_index = next((
            index for index, step in enumerate(group_steps)
            if step['id'] == destination_id
        ), None)
        if start_index is None:
            return {'ret': 'error', 'msg': '재실행할 Destination 단계를 찾을 수 없습니다.'}
        failure_steps = [
            step for index, step in enumerate(group_steps[start_index:], start=start_index)
            if index == start_index or step.get('enabled')
        ]
        if not _enqueue_dispatch_group(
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
        ):
            return {'ret': 'error', 'msg': 'Destination 재실행 작업 등록에 실패했습니다.'}
        with F.app.app_context():
            db.session.query(ModelFPItem).filter(
                ModelFPItem.id == event_id
            ).update({
                'dispatch_status': 'ENQUEUED',
                'dispatch_retry_count': 0,
                'dispatch_retry_at': None,
                'dispatch_failure_logged': False,
            }, synchronize_session=False)
            db.session.commit()
        return {
            'ret': 'success',
            'msg': '선택한 Destination 단계부터 후속 단계까지 다시 등록했습니다.',
        }

    @staticmethod
    def _handle_dispatch_log_retry(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """로그 스냅샷을 현재 Destination 설정으로 재실행하고 중복 작업을 방지한다."""
        try:
            log_id = int(arg1)
        except (TypeError, ValueError):
            return {'ret': 'error', 'msg': '로그 ID가 올바르지 않습니다.'}

        dedupe_key = f'dispatch-log-retry:{log_id}'
        with F.app.app_context():
            log_item = db.session.query(ModelFPDispatchLog).filter(
                ModelFPDispatchLog.id == log_id
            ).with_for_update().first()
            if log_item is None:
                return {'ret': 'error', 'msg': '로그를 찾을 수 없습니다.'}

            destination_id = log_item.destination_id
            destination_item = ModelFPDestination.get_by_id(destination_id)
            if destination_item is None:
                return {'ret': 'error', 'msg': 'Destination 단계를 찾을 수 없습니다.'}
            if destination_item.group_id is None:
                return {'ret': 'error', 'msg': '그룹에 속하지 않은 Destination 단계입니다.'}

            context_data = log_item.context_data
            fp_item_id = log_item.fp_item_id
            has_saved_snapshot = (
                isinstance(context_data, dict)
                and isinstance(context_data.get('item'), dict)
                and isinstance(context_data.get('raw'), dict)
            )
            if has_saved_snapshot:
                # 기존 로그와 DB에 저장되지 않은 수동 실행 로그는 당시 스냅샷을 사용한다.
                item_override = context_data['item']
                raw_override = context_data['raw']
            elif fp_item_id is not None:
                # 정규화된 로그는 fp_item을 원본으로 삼아 중복 스냅샷 없이 재실행한다.
                fp_item = ModelFPItem.get_by_id(fp_item_id)
                if fp_item is None:
                    return {
                        'ret': 'error',
                        'msg': '연결된 GDS 변경 이벤트가 없어 재실행할 수 없습니다.',
                    }
                item_override = fp_item.as_dict()
                raw_override = fp_item.data if isinstance(fp_item.data, dict) else {}
                if (
                    isinstance(context_data, dict)
                    and context_data.get('local_path')
                    and not item_override.get('local_path')
                ):
                    item_override['local_path'] = context_data['local_path']
            else:
                return {
                    'ret': 'error',
                    'msg': '이 로그에는 재실행에 필요한 이벤트 스냅샷이 없습니다.',
                }

            group_id = destination_item.group_id

            # 같은 로그 ID로 중복 요청하는 경우, 이미 완료된 재실행이라도 다시 접수하지 않는다.
            existing_retry = db.session.query(ModelFPDispatchJob.id).filter(
                ModelFPDispatchJob.dedupe_key == dedupe_key
            ).first()
            if existing_retry:
                return {
                    'ret': 'error',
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
                    return {
                        'ret': 'error',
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
                    return {
                        'ret': 'error',
                        'msg': '같은 수동 이벤트의 해당 그룹에 대기 중이거나 실행 중인 작업이 있습니다.',
                    }

            group_steps = [
                step.as_dict()
                for step in ModelFPDestination.get_by_group(group_id)
            ]

        start_index = next((
            index for index, step in enumerate(group_steps)
            if step['id'] == int(destination_id)
        ), None)
        if start_index is None:
            return {'ret': 'error', 'msg': '그룹에서 재실행할 단계를 찾을 수 없습니다.'}
        failure_steps = [
            step for index, step in enumerate(group_steps[start_index:], start=start_index)
            if index == start_index or step.get('enabled')
        ]
        if not _enqueue_dispatch_group(
            group_id,
            fp_item_id,
            item_override,
            raw_override,
            failure_steps,
            dedupe_key=dedupe_key,
            start_destination_id=destination_id,
            force=True,
        ):
            return {
                'ret': 'error',
                'msg': 'DB 작업 대기열에 재실행 작업을 등록하지 못했습니다. 실패 이력을 확인하세요.',
            }
        return {
            'ret': 'success',
            'msg': '현재 저장된 Destination 설정으로 선택한 단계부터 그룹의 후속 단계를 다시 등록했습니다.',
        }
