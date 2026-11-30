"""그룹 내 Destination 실행 순서와 재개를 관리한다."""

from typing import Any

from ..persistence.models import (
    ModelFPDestination,
    ModelFPDispatchGroup,
    ModelFPDispatchLog,
)
from ...setup import F, P, db
from .queue import (
    DispatchDeferred,
    _get_dispatch_buffer_wait_seconds,
    _set_dispatch_job_progress,
)
from ..policies.rate_limit import is_retryable_response
from .buffer import get_buffer_settings
from ..domain.paths import get_folder_buffer_key
from ..domain.status import RATE_LIMIT_EXECUTION_STAGE
from ..config.presets import get_destination_presets
from ..destinations.registry import get_dispatcher
from .runner import run_buffered_dispatch_batch, run_single_dispatch


def _run_dispatch_group_batch(
    jobs: list[dict[str, Any]], worker_id: str,
) -> None:
    """같은 그룹·폴더의 이벤트를 단계 순서대로 처리하며 버퍼 설정을 적용한다."""
    if not jobs:
        return

    first_job = jobs[0]
    group_id = int(first_job['group_id'])
    with F.app.app_context():
        if first_job.get('destination_ids'):
            snapshot_ids = [int(item) for item in first_job['destination_ids']]
            step_rows = db.session.query(ModelFPDestination).filter(
                ModelFPDestination.id.in_(snapshot_ids)
            ).all()
            step_by_id = {step.id: step for step in step_rows}
            missing_ids = [item for item in snapshot_ids if item not in step_by_id]
            if missing_ids:
                raise RuntimeError(
                    f'접수 당시 Destination 단계가 삭제되었습니다. destination_ids={missing_ids}'
                )
            all_steps = [step_by_id[item].as_dict() for item in snapshot_ids]
        else:
            all_steps = [
                item.as_dict()
                for item in ModelFPDestination.get_by_group(group_id)
            ]

        job_ids = [int(job['id']) for job in jobs]
        log_rows = db.session.query(
            ModelFPDispatchLog.job_id,
            ModelFPDispatchLog.destination_id,
            ModelFPDispatchLog.status,
            ModelFPDispatchLog.status_code,
        ).filter(
            ModelFPDispatchLog.job_id.in_(job_ids)
        ).order_by(ModelFPDispatchLog.id).all()

    completed = {}
    transient_attempts = {}
    for row in log_rows:
        completed.setdefault(row.job_id, {})[row.destination_id] = (
            row.status, row.status_code,
        )
        if is_retryable_response({
            'status': row.status,
            'status_code': row.status_code,
        }):
            key = (row.job_id, row.destination_id)
            transient_attempts[key] = transient_attempts.get(key, 0) + 1

    start_destination_id = (
        first_job.get('current_destination_id')
        or first_job.get('start_destination_id')
    )
    if start_destination_id is not None:
        start_index = next((
            index for index, step in enumerate(all_steps)
            if step['id'] == int(start_destination_id)
        ), None)
        if start_index is None:
            raise RuntimeError(
                f'재개할 Destination 단계를 찾을 수 없습니다. destination_id={start_destination_id}'
            )
        steps = all_steps[start_index:]
    else:
        steps = all_steps

    stopped_job_ids = set()
    for step in steps:
        destination_id = int(step['id'])
        active_jobs = []
        retry_counts = []
        for job in jobs:
            if job['id'] in stopped_job_ids:
                continue
            previous = completed.get(job['id'], {}).get(destination_id)
            retry_current_step = (
                job.get('current_destination_id') == destination_id
                and previous is not None
                and is_retryable_response({
                    'status': previous[0],
                    'status_code': previous[1],
                })
            )
            if previous is not None and not retry_current_step:
                if previous[0] != 'SUCCESS':
                    stopped_job_ids.add(job['id'])
                continue
            active_jobs.append(job)
            retry_counts.append(max(
                int(job.get('action_attempts') or 0),
                transient_attempts.get((job['id'], destination_id), 0),
            ))

        if not active_jobs:
            continue

        buffer_settings = get_buffer_settings(step)
        folder_key = get_folder_buffer_key(
            active_jobs[0].get('item_data') or {}
        )
        buffer_enabled = buffer_settings['interval'] > 0 and bool(folder_key)
        already_buffered = (
            all(
                job.get('current_destination_id') == destination_id
                for job in active_jobs
            )
            or (
                destination_id == all_steps[0]['id']
                and first_job.get('current_destination_id') is None
                and first_job.get('execution_stage') in (None, 'RETRY_WAIT')
                and first_job.get('start_destination_id') is None
            )
        )
        if (
            buffer_enabled
            and not already_buffered
            and not any(job.get('force') for job in active_jobs)
        ):
            wait_seconds = _get_dispatch_buffer_wait_seconds(
                active_jobs, destination_id, buffer_settings,
            )
            raise DispatchDeferred(
                wait_seconds,
                destination_id,
                'BUFFER_WAIT',
                action_attempts=max(retry_counts or [0]),
                reason=f'같은 폴더의 Destination 이벤트를 {wait_seconds:.1f}초 동안 모읍니다.',
            )

        dispatcher = get_dispatcher(
            step, get_destination_presets(),
        )
        if dispatcher.worker_queue_stage:
            for job in active_jobs:
                _set_dispatch_job_progress(
                    job['id'], worker_id, destination_id, RATE_LIMIT_EXECUTION_STAGE
                )
            raise DispatchDeferred(
                dispatcher.worker_queue_wait_seconds,
                destination_id,
                dispatcher.worker_queue_stage,
                action_attempts=max(retry_counts or [0]),
                reason=dispatcher.worker_queue_reason,
            )

        if buffer_enabled:
            for job in active_jobs:
                _set_dispatch_job_progress(
                    job['id'], worker_id, destination_id, RATE_LIMIT_EXECUTION_STAGE
                )
            results = run_buffered_dispatch_batch(
                active_jobs,
                destination_id,
                retry_count=max(retry_counts or [0]),
                worker_id=worker_id,
            )
        else:
            results = []
            for job, retry_count in zip(active_jobs, retry_counts):
                _set_dispatch_job_progress(
                    job['id'], worker_id, destination_id, RATE_LIMIT_EXECUTION_STAGE
                )
                result = run_single_dispatch(
                    fp_item_id=job.get('fp_item_id'),
                    destination_id=destination_id,
                    item_override=job.get('item_data'),
                    raw_override=job.get('raw_data'),
                    job_id=job['id'],
                    worker_id=worker_id,
                    retry_count=retry_count,
                )
                results.append(result)

        failed_jobs = [
            job for job, result in zip(active_jobs, results)
            if result and result.get('status') != 'SUCCESS'
        ]
        for job in failed_jobs:
            stopped_job_ids.add(job['id'])
            P.logger.error(
                'Stopping group execution after destination failure: '
                'group_id=%s destination_id=%s job_id=%s',
                group_id, destination_id, job['id'],
            )

    for job in jobs:
        _set_dispatch_job_progress(job['id'], worker_id, None, 'GROUP')


def _run_dispatch_group(
    group_id: int, fp_item_id: int | None,
    item_override: dict[str, Any], raw_data: dict[str, Any],
    start_destination_id: int | None = None,
    destination_ids: list[int] | None = None,
    job_id: int | None = None, worker_id: str | None = None,
    retry_destination_id: int | None = None,
    action_attempts: int = 0,
) -> list[dict[str, Any]]:
    """그룹 내부 Destination을 순차 실행하고 지연된 단계부터 재개한다."""
    with F.app.app_context():
        group_item = ModelFPDispatchGroup.get_by_id(int(group_id))
        if group_item is None:
            raise RuntimeError(
                f'Destination 그룹을 찾을 수 없습니다. group_id={group_id}'
            )

        # 비활성화는 신규 이벤트 접수에만 적용하고 이미 등록된 작업은 완료한다.
        if destination_ids:
            snapshot_ids = [int(destination_id) for destination_id in destination_ids]
            step_rows = db.session.query(ModelFPDestination).filter(
                ModelFPDestination.id.in_(snapshot_ids)
            ).all()
            step_by_id = {step.id: step for step in step_rows}
            missing_ids = [
                destination_id
                for destination_id in snapshot_ids
                if destination_id not in step_by_id
            ]
            if missing_ids:
                raise RuntimeError(
                    f'접수 당시 Destination 단계가 삭제되었습니다. destination_ids={missing_ids}'
                )
            all_steps = [
                step_by_id[destination_id].as_dict()
                for destination_id in snapshot_ids
            ]
        else:
            # 스냅샷이 없는 기존 작업은 현재 그룹의 단계 목록을 사용한다.
            all_steps = [
                item.as_dict()
                for item in ModelFPDestination.get_by_group(group_id)
            ]

    if start_destination_id is not None:
        start_index = next((
            index for index, item in enumerate(all_steps)
            if item['id'] == int(start_destination_id)
        ), None)
        if start_index is None:
            raise RuntimeError(
                f'재개할 Destination 단계를 찾을 수 없습니다. destination_id={start_destination_id}'
            )
        steps = (
            all_steps[start_index:]
            if destination_ids
            else [
                item
                for index, item in enumerate(all_steps[start_index:], start=start_index)
                if index == start_index or item.get('enabled')
            ]
        )
    else:
        steps = (
            all_steps
            if destination_ids
            else [item for item in all_steps if item.get('enabled')]
        )

    completed_destination_statuses = {}
    transient_attempt_counts = {}
    if job_id is not None:
        with F.app.app_context():
            log_rows = db.session.query(
                ModelFPDispatchLog.destination_id,
                ModelFPDispatchLog.status,
                ModelFPDispatchLog.status_code,
            ).filter(
                ModelFPDispatchLog.job_id == job_id
            ).order_by(ModelFPDispatchLog.id).all()
            for row in log_rows:
                completed_destination_statuses[row[0]] = (row[1], row[2])
                if is_retryable_response({
                    'status': row[1],
                    'status_code': row[2],
                }):
                    transient_attempt_counts[row[0]] = (
                        transient_attempt_counts.get(row[0], 0) + 1
                    )

    results = []
    for step in steps:
        previous_result = completed_destination_statuses.get(step['id'])
        retry_current_step = (
            step['id'] == retry_destination_id
            and (
                previous_result is None
                or is_retryable_response({
                    'status': previous_result[0],
                    'status_code': previous_result[1],
                })
            )
        )
        if previous_result is not None and not retry_current_step:
            if previous_result[0] != 'SUCCESS':
                P.logger.error(
                    'Stopping group execution after destination failure: '
                    'group_id=%s destination_id=%s',
                    group_id, step['id'],
                )
                break
            continue

        dispatcher = get_dispatcher(
            step, get_destination_presets(),
        )
        if job_id is not None and dispatcher.worker_queue_stage:
            raise DispatchDeferred(
                dispatcher.worker_queue_wait_seconds,
                step['id'],
                dispatcher.worker_queue_stage,
                action_attempts=0,
                reason=dispatcher.worker_queue_reason,
            )

        if job_id is not None:
            _set_dispatch_job_progress(
                job_id, worker_id, step['id'], RATE_LIMIT_EXECUTION_STAGE
            )
        result = run_single_dispatch(
            fp_item_id=fp_item_id,
            destination_id=step['id'],
            item_override=item_override,
            raw_override=raw_data,
            job_id=job_id,
            worker_id=worker_id,
            retry_count=(
                max(
                    action_attempts,
                    transient_attempt_counts.get(step['id'], 0),
                )
                if step['id'] == retry_destination_id else 0
            ),
        )
        if result is None:
            raise RuntimeError(
                f'Destination 실행 결과가 없습니다. group_id={group_id}, destination_id={step["id"]}'
            )
        result.pop('context_data', None)
        results.append(result)
        if result.get('status') != 'SUCCESS':
            P.logger.error(
                'Stopping group execution after destination failure: '
                'group_id=%s destination_id=%s name="%s"',
                group_id, step['id'], step.get('name'),
            )
            break

    if job_id is not None:
        _set_dispatch_job_progress(job_id, worker_id, None, 'GROUP')
    return results
