"""Dispatch 이력 응답 데이터 구성."""

import re
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from ...model import ModelFPItem
from ..domain.status import (
    classify_event_status,
    classify_group_status,
    count_action_statuses,
    is_failed_action_status,
)
from ..persistence.models import (
    ModelFPDestination,
    ModelFPDispatchGroup,
    ModelFPDispatchJob,
    ModelFPDispatchLog,
)
from ..policies.rate_limit import is_retryable_response
from ..transport.http import mask_sensitive_text, mask_sensitive_url
from .payload import parse_integer, parse_positive_integer_ids


def _serialize_dispatch_log(log_item: ModelFPDispatchLog) -> dict[str, Any]:
    """이벤트 상세 화면에 표시할 Destination 실행 이력을 직렬화한다."""
    data = log_item.as_dict()
    context_data = data.pop('context_data', None)
    if isinstance(context_data, dict):
        data['local_path'] = context_data.get('local_path')
    data.pop('request_headers', None)
    data.pop('job_id', None)
    # 이전 버전에서 평문으로 저장된 이력도 API 응답 직전에 다시 마스킹한다.
    data['request_url'] = mask_sensitive_url(data.get('request_url'))
    for field in ('request_body', 'response_data', 'error_message'):
        if data.get(field) is not None:
            data[field] = mask_sensitive_text(data[field])
    # 이전 버전에서 저장한 VFS 성공 응답은 이력 상세에서 제외하되,
    # 실패 응답은 다른 Destination과 동일하게 원인 분석에 사용할 수 있도록 표시한다.
    request_url = str(data.get('request_url') or '')
    if (
        str(data.get('status') or '').upper() == 'SUCCESS'
        and re.search(r'/vfs/(?:refresh|forget)(?:[?#]|$)', urlsplit(request_url).path, re.IGNORECASE)
    ):
        data['response_data'] = None
    return data


def _get_job_destination_ids(
    job: ModelFPDispatchJob,
    destinations_by_group: dict[int, list[ModelFPDestination]],
    snapshot_ids: list[int] | None = None,
) -> list[int]:
    """Job 스냅샷 또는 기존 그룹 설정에서 실행 동작을 복원한다."""
    destination_ids = (
        snapshot_ids
        if snapshot_ids is not None
        else parse_positive_integer_ids(
            getattr(job, 'destination_ids', None),
        )
    )

    if not getattr(job, 'destination_ids', None):
        return [
            step.id
            for step in destinations_by_group.get(job.group_id, [])
        ]
    if not destination_ids:
        return []

    raw_orders = getattr(job, 'destination_orders', None)
    if not isinstance(raw_orders, dict) or not raw_orders:
        return destination_ids

    order_by_id = {}
    for raw_id, raw_order in raw_orders.items():
        destination_id = parse_integer(raw_id)
        order = parse_integer(raw_order)
        if destination_id is None or destination_id <= 0 or order is None:
            continue
        order_by_id[destination_id] = order

    positions = {
        destination_id: index
        for index, destination_id in enumerate(destination_ids)
    }
    return sorted(
        destination_ids,
        key=lambda destination_id: (
            order_by_id.get(destination_id, positions[destination_id]),
            positions[destination_id],
        ),
    )


def build_dispatch_event_data(
    item: ModelFPItem, jobs: list[ModelFPDispatchJob],
    logs: list[ModelFPDispatchLog], groups_by_id: dict[int, ModelFPDispatchGroup],
    destinations_by_group: dict[int, list[ModelFPDestination]],
    include_details: bool = True, include_groups: bool = True,
) -> dict[str, Any]:
    """GDS 이벤트 하나에 연결된 그룹 작업과 Destination 액션을 묶는다."""
    ordered_jobs = sorted(jobs, key=lambda job: job.id)
    jobs_by_id = {job.id: job for job in ordered_jobs}
    logs_by_job = {}
    legacy_logs = []
    for log_item in logs:
        if log_item.job_id is None or log_item.job_id not in jobs_by_id:
            legacy_logs.append(log_item)
        else:
            logs_by_job.setdefault(log_item.job_id, []).append(log_item)

    all_destinations_by_id = {
        step.id: step
        for group_steps in destinations_by_group.values()
        for step in group_steps
    }
    group_results = []
    latest_action_statuses = {}
    # 그룹별 최신 작업을 기준으로 종료 상태를 판단하되, 진행 중인 이전 작업은 유지한다.
    latest_job_by_group = {}
    active_jobs = []
    for job in ordered_jobs:
        if job.status in ('PENDING', 'RUNNING'):
            active_jobs.append(job)
        previous_job = latest_job_by_group.get(job.group_id)
        if previous_job is None or job.id > previous_job.id:
            latest_job_by_group[job.group_id] = job

    status_jobs_by_id = {
        job.id: job for job in active_jobs
    }
    for job in latest_job_by_group.values():
        status_jobs_by_id[job.id] = job
    # 그룹이 삭제되어도 보존된 Job은 이벤트 상태를 판정하는 근거로 유지한다.
    latest_job_statuses = [
        (job.status, job.execution_stage)
        for job in status_jobs_by_id.values()
    ]

    for job in ordered_jobs:
        group = groups_by_id.get(job.group_id)
        snapshot_destination_ids = parse_positive_integer_ids(
            getattr(job, 'destination_ids', None),
        )
        group_destination_ids = _get_job_destination_ids(
            job, destinations_by_group, snapshot_destination_ids,
        )
        job_logs = sorted(
            logs_by_job.get(job.id, []),
            key=lambda row: (row.created_time or datetime.min, row.id),
        )
        logs_by_destination = {}
        for log_item in job_logs:
            logs_by_destination.setdefault(log_item.destination_id, []).append(log_item)

        if job.start_destination_id is not None:
            start_index = next((
                index for index, destination_id in enumerate(group_destination_ids)
                if destination_id == job.start_destination_id
            ), None)
            if start_index is not None:
                group_step_ids = [
                    destination_id
                    for index, destination_id in enumerate(
                        group_destination_ids[start_index:],
                        start=start_index,
                    )
                    if (
                        index == start_index
                        or destination_id not in all_destinations_by_id
                        or all_destinations_by_id[destination_id].enabled
                        or destination_id in logs_by_destination
                        or destination_id in snapshot_destination_ids
                    )
                ]
            else:
                group_step_ids = [
                    destination_id
                    for destination_id in group_destination_ids
                    if destination_id in logs_by_destination
                ]
        else:
            # 삭제된 동작도 Job의 실행 계획에 포함되어 있었다면 이력에 표시한다.
            group_step_ids = [
                destination_id
                for destination_id in group_destination_ids
                if (
                    destination_id not in all_destinations_by_id
                    or all_destinations_by_id[destination_id].enabled
                    or destination_id in logs_by_destination
                    or destination_id == job.current_destination_id
                    or destination_id in snapshot_destination_ids
                )
            ]

        actions = []
        for destination_id in group_step_ids:
            step = all_destinations_by_id.get(destination_id)
            step_logs = logs_by_destination.get(destination_id, [])
            status = (
                step_logs[-1].status or 'ERROR'
                if step_logs else 'PENDING'
            )
            if (
                job.status == 'FAILED'
                and job.current_destination_id == destination_id
                and not step_logs
            ):
                # 로그를 남기기 전에 현재 동작에서 예외가 발생한 경우도 실패로 표시한다.
                status = 'ERROR'
            details = (
                [_serialize_dispatch_log(row) for row in step_logs]
                if include_details else []
            )

            parallel_order = (
                (job.destination_orders or {}).get(str(job.current_destination_id))
                if job.execution_stage == 'PARALLEL'
                and job.current_destination_id is not None else None
            )
            parallel_retry_pending = bool(
                step_logs and is_retryable_response({
                    'status': step_logs[-1].status,
                    'status_code': getattr(step_logs[-1], 'status_code', None),
                })
            )
            is_active_parallel_step = (
                parallel_order is not None
                and (job.destination_orders or {}).get(str(destination_id)) == parallel_order
                and (not step_logs or parallel_retry_pending)
            )
            if is_active_parallel_step and job.status == 'RUNNING':
                status = 'RUNNING'
            elif is_active_parallel_step and job.status == 'PENDING':
                status = 'PENDING'
            elif job.current_destination_id == destination_id:
                if job.status == 'RUNNING':
                    status = 'RUNNING'
                elif job.status == 'PENDING':
                    # 큐 내부 상태는 실행 이력에서 별도 상태로 노출하지 않는다.
                    status = 'PENDING'
            elif not step_logs and job.status in ('PENDING', 'RUNNING'):
                status = 'PENDING'
            retry_state = None
            if (
                job.current_destination_id == destination_id
                and int(job.action_attempts or 0) > 0
            ):
                if job.status == 'PENDING':
                    retry_state = 'WAITING'
                elif job.status == 'RUNNING':
                    retry_state = 'RUNNING'

            # 그룹이 삭제된 이력도 이벤트의 성공·실패 집계에서 제외하지 않는다.
            latest_action_statuses[(job.group_id, destination_id)] = status
            logged_name = next(
                (
                    getattr(log_item, 'destination_name', None)
                    for log_item in reversed(step_logs)
                    if getattr(log_item, 'destination_name', None)
                ),
                None,
            )
            actions.append({
                'destination_id': destination_id,
                'destination_name': (
                    step.name if step is not None
                    else logged_name or f'동작 #{destination_id}'
                ),
                'preset_key': (
                    step.profile.preset_key
                    if step is not None and getattr(step, 'profile', None)
                    else getattr(step, 'preset_key', None)
                    if step is not None else None
                ),
                'status': status,
                'retry_state': retry_state,
                'details': details,
            })

        known_destination_ids = set(group_step_ids)
        for log_item in job_logs:
            if log_item.destination_id in known_destination_ids:
                continue
            status = log_item.status or 'ERROR'
            latest_action_statuses[(job.group_id, log_item.destination_id)] = status
            actions.append({
                'destination_id': log_item.destination_id,
                'destination_name': log_item.destination_name or f'동작 #{log_item.destination_id}',
                'preset_key': None,
                'status': status,
                'details': (
                    [_serialize_dispatch_log(log_item)] if include_details else []
                ),
            })

        group_status = classify_group_status(
            job.status,
            [action['status'] for action in actions],
        )

        if include_groups:
            group_results.append({
                'job_id': job.id,
                'group_id': job.group_id,
                'group_name': group.name if group else f'그룹 #{job.group_id}',
                'job_status': job.status,
                'status': group_status,
                'attempt_count': job.attempt_count,
                'action_attempts': job.action_attempts,
                'current_destination_id': job.current_destination_id,
                'execution_stage': job.execution_stage,

                'available_time': (
                    job.available_time.isoformat(sep=' ', timespec='seconds')
                    if job.available_time else None
                ),
                'last_error': job.last_error,
                'created_time': job.created_time.isoformat(sep=' ', timespec='seconds') if job.created_time else None,
                'started_time': job.started_time.isoformat(sep=' ', timespec='seconds') if job.started_time else None,
                'completed_time': (
                    job.completed_time.isoformat(sep=' ', timespec='seconds')
                    if job.completed_time else None
                ),

                'actions': actions,
            })

    # 이전 버전에서 생성된 job_id 없는 로그도 이벤트 상세에 포함한다.
    legacy_by_group = {}
    for log_item in legacy_logs:
        destination = next((
            step for steps in destinations_by_group.values()
            for step in steps if step.id == log_item.destination_id
        ), None)
        group_id = destination.group_id if destination else None
        key = group_id if group_id is not None else 0
        legacy_by_group.setdefault(key, []).append(log_item)

    for group_id, group_logs in legacy_by_group.items():
        group = groups_by_id.get(group_id)
        actions = []
        logs_by_destination = {}
        for log_item in sorted(
            group_logs,
            key=lambda row: (row.created_time or datetime.min, row.id),
        ):
            logs_by_destination.setdefault(log_item.destination_id, []).append(log_item)

        for destination_id, destination_logs in logs_by_destination.items():
            destination = next((
                step for step in destinations_by_group.get(group_id, [])
                if step.id == destination_id
            ), None)
            latest_log = destination_logs[-1]
            status = latest_log.status or 'ERROR'
            legacy_key = (group_id if group_id is not None else 0, destination_id)
            if legacy_key not in latest_action_statuses:
                latest_action_statuses[legacy_key] = status
            actions.append({
                'destination_id': destination_id,
                'destination_name': latest_log.destination_name or f'동작 #{destination_id}',
                'preset_key': (
                    destination.profile.preset_key
                    if destination and getattr(destination, 'profile', None)
                    else getattr(destination, 'preset_key', None)
                    if destination else None
                ),
                'status': status,
                'details': (
                    [_serialize_dispatch_log(row) for row in destination_logs]
                    if include_details else []
                ),
            })
        if include_groups:
            group_results.append({
                'job_id': None,
                'group_id': group_id or None,
                'group_name': group.name if group else '이전 실행 이력',
                'job_status': None,
                'attempt_count': 0,
                'last_error': None,
                'created_time': None,
                'started_time': None,
                'completed_time': None,
                'actions': actions,
            })

    action_statuses = list(latest_action_statuses.values())
    event_status = classify_event_status(
        item.dispatch_status,
        latest_job_statuses,
        action_statuses,
        has_activity=bool(jobs or logs),
    )
    counts = count_action_statuses(action_statuses)
    return {
        'id': item.id,
        'created_time': item.created_time.isoformat(sep=' ', timespec='seconds') if item.created_time else None,
        'mode': item.mode,
        'scan_mode': item.scan_mode or 'ADD',
        'status': event_status,
        'gds_path': item.gds_path or '',
        'counts': counts,
        'groups': group_results,
    }


def get_latest_failed_destination_ids(
    event_data: dict[str, Any],
) -> dict[int, list[int]]:
    """상세 화면과 동일한 최신 상태 판정으로 실패한 Destination ID를 반환한다."""
    latest_statuses = {}
    for group_data in event_data.get('groups') or []:
        group_id = group_data.get('group_id')
        if group_id is None or int(group_id) <= 0:
            continue

        is_legacy_group = group_data.get('job_id') is None
        for action in group_data.get('actions') or []:
            destination_id = action.get('destination_id')
            if destination_id is None:
                continue
            key = (int(group_id), int(destination_id))
            status = str(action.get('status') or 'ERROR').upper()
            if is_legacy_group:
                # Job 연결이 없는 과거 로그는 Job 기반 최신 상태가 있을 때 덮어쓰지 않는다.
                latest_statuses.setdefault(key, status)
            else:
                # 상세 데이터는 Job ID 오름차순이므로 뒤에 나온 Job 상태가 현재 결과다.
                latest_statuses[key] = status

    failed_by_group = {}
    for (group_id, destination_id), status in latest_statuses.items():
        if is_failed_action_status(status):
            failed_by_group.setdefault(group_id, []).append(destination_id)

    return {
        group_id: sorted(destination_ids)
        for group_id, destination_ids in failed_by_group.items()
    }
