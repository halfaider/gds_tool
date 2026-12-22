"""그룹의 실행 계획 순서와 재개를 관리한다."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from threading import BoundedSemaphore
from typing import Any

from ...setup import F, P, db
from ..config.presets import get_destination_presets
from ..config.profile import resolve_destination_config
from ..destinations.registry import get_dispatcher
from ..domain.paths import get_folder_buffer_key
from ..domain.plan import (
    build_destination_plan,
    filter_plan_from_order,
    get_plan_start_order,
)
from ..domain.status import RATE_LIMIT_EXECUTION_STAGE
from ..persistence.models import (
    ModelFPDestination,
    ModelFPDispatchGroup,
    ModelFPDispatchLog,
)
from ..persistence.transaction import is_transient_database_error
from ..policies.rate_limit import is_retryable_response
from .buffer import get_buffer_deadline, get_buffer_settings
from .queue_lifecycle import (
    DispatchDeferred,
    DispatchLeaseOwnershipError,
    prepare_dispatch_buffer_plan_order_state,
    set_dispatch_job_progress,
)
from .runner import run_buffered_dispatch_batch, run_single_dispatch

_PARALLEL_DESTINATION_MAX_WORKERS = 4
_PARALLEL_DESTINATION_SEMAPHORE = BoundedSemaphore(
    _PARALLEL_DESTINATION_MAX_WORKERS,
)


class DispatchBatchOutcomeError(RuntimeError):
    """배치 내 개별 작업 오류와 남은 작업의 대기를 함께 전달한다."""

    def __init__(
        self,
        errors: dict[int, Exception],
        deferred: DispatchDeferred | None = None,
    ) -> None:
        self.errors = dict(errors)
        self.deferred = deferred
        super().__init__(
            f'배치 실행 중 {len(self.errors)}개 이벤트 작업에서 오류가 발생했습니다.'
        )


def _resolve_group_destinations(
    group_id: int,
    snapshot_ids: list[int] | None,
) -> list[dict[str, Any]]:
    """그룹의 Destination을 조회하고 접수 당시 스냅샷 설정을 복원한다."""
    with F.app.app_context():
        group_exists = db.session.query(ModelFPDispatchGroup.id).filter(
            ModelFPDispatchGroup.id == int(group_id)
        ).first() is not None
        if not group_exists:
            raise RuntimeError(
                f'Destination 그룹을 찾을 수 없습니다. group_id={group_id}'
            )

        normalized_snapshot_ids = [
            int(destination_id) for destination_id in (snapshot_ids or [])
        ]
        if normalized_snapshot_ids:
            destination_rows = db.session.query(ModelFPDestination).filter(
                ModelFPDestination.id.in_(normalized_snapshot_ids)
            ).all()
            destination_by_id = {
                destination.id: destination for destination in destination_rows
            }
            missing_ids = [
                destination_id
                for destination_id in normalized_snapshot_ids
                if destination_id not in destination_by_id
            ]
            if missing_ids:
                raise RuntimeError(
                    '접수 당시 실행 동작이 삭제되었습니다. '
                    f'destination_ids={missing_ids}'
                )
            return [
                resolve_destination_config(
                    destination_by_id[destination_id].as_dict(),
                    destination_by_id[destination_id].profile.as_dict(),
                )
                for destination_id in normalized_snapshot_ids
            ]

        return [
            resolve_destination_config(
                destination.as_dict(), destination.profile.as_dict(),
            )
            for destination in ModelFPDestination.get_by_group(group_id)
            if destination.enabled
        ]


def _build_plan(
    destinations: list[dict[str, Any]],
    orders: dict[str, Any] | None,
    start_id: int | None,
) -> list[dict[str, Any]]:
    """Destination 스냅샷과 재개 위치로 실행 계획을 구성한다."""
    plan = build_destination_plan(destinations, orders)
    try:
        start_order = get_plan_start_order(plan, start_id)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    return filter_plan_from_order(plan, start_order)


def _run_parallel_destination(
    destination: dict[str, Any],
    fp_item_id: int | None,
    item_override: dict[str, Any],
    raw_data: dict[str, Any],
    job_id: int | None,
    worker_id: str | None,
    retry_count: int,
) -> dict[str, Any]:
    """실행 계획의 병렬 순서에 속한 실행 동작 하나를 수행한다."""
    with F.app.app_context():
        dispatcher = get_dispatcher(destination, get_destination_presets())
    if job_id is not None and dispatcher.worker_queue_stage:
        raise DispatchDeferred(
            dispatcher.worker_queue_wait_seconds,
            int(destination['id']),
            dispatcher.worker_queue_stage,
            action_attempts=retry_count,
            reason=dispatcher.worker_queue_reason,
        )

    with _PARALLEL_DESTINATION_SEMAPHORE:
        result = run_single_dispatch(
            fp_item_id=fp_item_id,
            destination_id=int(destination['id']),
            item_override=item_override,
            raw_override=raw_data,
            job_id=job_id,
            worker_id=worker_id,
            retry_count=retry_count,
            worker_dispatch=True,
        )
    if result is None:
        raise RuntimeError(
            f'실행 동작 결과가 없습니다. destination_id={destination["id"]}'
        )
    return result


def _run_parallel_destination_plan_group(
    destinations: list[dict[str, Any]],
    fp_item_id: int | None,
    item_override: dict[str, Any],
    raw_data: dict[str, Any],
    job_id: int | None,
    worker_id: str | None,
    retry_counts: dict[int, int],
) -> list[dict[str, Any]]:
    """실행 계획의 같은 순서에 속한 동작을 병렬 실행하고 결과를 취합한다."""
    results_by_id = {}
    deferred = []
    errors = []
    with ThreadPoolExecutor(
        max_workers=min(len(destinations), _PARALLEL_DESTINATION_MAX_WORKERS),
        thread_name_prefix='gds-dispatch-parallel',
    ) as executor:
        future_destinations = {
            executor.submit(
                _run_parallel_destination,
                destination,
                fp_item_id,
                item_override,
                raw_data,
                job_id,
                worker_id,
                retry_counts.get(int(destination['id']), 0),
            ): destination
            for destination in destinations
        }
        for future in as_completed(future_destinations):
            destination = future_destinations[future]
            try:
                results_by_id[int(destination['id'])] = future.result()
            except DispatchDeferred as exc:
                deferred.append(exc)
            except Exception as exc:
                if is_transient_database_error(exc):
                    raise
                errors.append((int(destination['id']), exc))

    if deferred:
        # 같은 순서의 다른 동작이 대기 중이면 예외가 발생한 동작도 함께 보류한다.
        # 재개 시 성공한 동작은 로그로 건너뛰고, 실패한 동작을 다시 확인한다.
        raise deferred[0]
    if errors:
        ownership_error = next(
            (
                error for _destination_id, error in errors
                if isinstance(error, DispatchLeaseOwnershipError)
            ),
            None,
        )
        if ownership_error is not None:
            # Lease 예외를 일반 실행 오류로 감싸면 Worker가 소유권 상실을
            # 구분하지 못해 이미 소유권을 잃은 Job을 실패 처리할 수 있다.
            raise ownership_error
        destination_id, error = errors[0]
        raise RuntimeError(
            f'병렬 실행 동작 실패: destination_id={destination_id}: {error}'
        ) from error

    return [results_by_id[int(destination['id'])] for destination in destinations]


def _run_batch_destination_action(
    destination: dict[str, Any],
    jobs: list[dict[str, Any]],
    retry_counts: dict[int, int],
    worker_id: str,
    buffer_enabled: bool,
    update_progress: bool = False,
) -> tuple[dict[int, dict[str, Any]], list[DispatchDeferred], list[tuple[int, Exception]]]:
    """실행 동작 하나의 배치 또는 개별 이벤트 실행 결과를 수집한다."""
    results = {}
    deferred = []
    errors = []
    destination_id = int(destination['id'])
    try:
        with F.app.app_context():
            dispatcher = get_dispatcher(destination, get_destination_presets())
    except Exception as exc:
        if is_transient_database_error(exc):
            raise
        return results, deferred, [
            (int(job['id']), exc) for job in jobs
        ]
    if dispatcher.worker_queue_stage:
        return results, [DispatchDeferred(
            dispatcher.worker_queue_wait_seconds,
            destination_id,
            dispatcher.worker_queue_stage,
            action_attempts=max(retry_counts.values(), default=0),
            reason=dispatcher.worker_queue_reason,
        )], errors

    if buffer_enabled:
        try:
            with _PARALLEL_DESTINATION_SEMAPHORE:
                batch_results = run_buffered_dispatch_batch(
                    jobs,
                    destination_id,
                    retry_count=max(retry_counts.values(), default=0),
                    worker_id=worker_id,
                    update_progress=update_progress,
                )
            if any(result is None for result in batch_results):
                raise RuntimeError(
                    f'배치 Destination 실행 결과가 없습니다. destination_id={destination_id}'
                )
            results = {
                int(job['id']): result
                for job, result in zip(jobs, batch_results)
            }
        except DispatchDeferred as exc:
            deferred.append(exc)
        except Exception as exc:
            if is_transient_database_error(exc):
                raise
            errors.extend((int(job['id']), exc) for job in jobs)
        return results, deferred, errors

    for job in jobs:
        try:
            with _PARALLEL_DESTINATION_SEMAPHORE:
                result = run_single_dispatch(
                    fp_item_id=job.get('fp_item_id'),
                    destination_id=destination_id,
                    item_override=job.get('item_data'),
                    raw_override=job.get('raw_data'),
                    job_id=job['id'],
                    worker_id=worker_id,
                    retry_count=retry_counts.get(int(job['id']), 0),
                    worker_dispatch=not update_progress,
                )
            if result is None:
                raise RuntimeError(
                    f'Destination 실행 결과가 없습니다. destination_id={destination_id}'
                )
            results[int(job['id'])] = result
        except DispatchDeferred as exc:
            deferred.append(exc)
        except Exception as exc:
            if is_transient_database_error(exc):
                raise
            errors.append((int(job['id']), exc))

    return results, deferred, errors


def run_dispatch_group_batch(
    jobs: list[dict[str, Any]], worker_id: str,
) -> None:
    """같은 폴더 이벤트의 실행 계획을 처리하며 순서별 버퍼 설정을 적용한다."""
    if not jobs:
        return

    first_job = jobs[0]
    group_id = int(first_job['group_id'])
    # 이전 실행 계획의 Destination ID가 새 단계의 준비 실패에 남지 않도록 초기화한다.
    for job in jobs:
        set_dispatch_job_progress(
            job.get('id'), worker_id, None, 'GROUP',
        )
    destinations = _resolve_group_destinations(
        group_id, first_job.get('destination_ids'),
    )
    job_ids = [int(job['id']) for job in jobs]
    with F.app.app_context():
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
    plan = _build_plan(
        destinations, first_job.get('destination_orders'), start_destination_id,
    )

    stopped_job_ids = set()
    batch_errors: dict[int, Exception] = {}
    for plan_group in plan:
        # 이전 순서의 마지막 동작 ID를 현재 순서의 준비 오류로 오인하지 않는다.
        for job in jobs:
            if int(job['id']) not in stopped_job_ids:
                set_dispatch_job_progress(
                    job.get('id'), worker_id, None, 'GROUP',
                )
        plan_group_failed_job_ids = set()
        deferred = []
        target_specs = []
        folder_key = get_folder_buffer_key(
            first_job.get('item_data') or {},
        )
        plan_group_settings = [
            get_buffer_settings(destination)
            for destination in plan_group['destinations']
        ]
        plan_group_buffer_state = None
        if (
            folder_key
            and not any(job.get('force') for job in jobs)
            and any(item['interval'] > 0 for item in plan_group_settings)
        ):
            plan_group_buffer_state = prepare_dispatch_buffer_plan_order_state(
                jobs, worker_id, int(plan_group['order']),
            )

        for destination in plan_group['destinations']:
            destination_id = int(destination['id'])
            active_jobs = []
            retry_counts = {}
            for job in jobs:
                job_id = int(job['id'])
                if job_id in stopped_job_ids:
                    continue
                previous = completed.get(job_id, {}).get(destination_id)
                if previous is not None:
                    if previous[0] == 'SUCCESS':
                        continue
                    if not is_retryable_response({
                        'status': previous[0],
                        'status_code': previous[1],
                    }):
                        plan_group_failed_job_ids.add(job_id)
                        continue
                active_jobs.append(job)
                retry_counts[job_id] = max(
                    int(job.get('action_attempts') or 0)
                    if job.get('current_destination_id') == destination_id else 0,
                    transient_attempts.get((job_id, destination_id), 0),
                )

            if not active_jobs:
                continue

            buffer_settings = get_buffer_settings(destination)
            buffer_enabled = (
                buffer_settings['interval'] > 0 and bool(folder_key)
            )
            if (
                buffer_enabled
                and plan_group_buffer_state is not None
                and not any(job.get('force') for job in active_jobs)
            ):
                now = datetime.now()
                deadline = get_buffer_deadline(
                    buffer_settings, plan_group_buffer_state, now,
                )
                wait_seconds = (deadline - now).total_seconds()
                if wait_seconds > 0:
                    deferred.append(DispatchDeferred(
                        wait_seconds,
                        destination_id,
                        'BUFFER_WAIT',
                        action_attempts=max(retry_counts.values(), default=0),
                        reason=(
                            '같은 폴더의 Destination 이벤트를 '
                            f'{wait_seconds:.1f}초 동안 모읍니다.'
                        ),
                    ))
                    continue

            try:
                dispatcher = get_dispatcher(destination, get_destination_presets())
            except Exception as exc:
                failed_job_ids = [int(job['id']) for job in active_jobs]
                for failed_job_id in failed_job_ids:
                    batch_errors[failed_job_id] = exc
                    plan_group_failed_job_ids.add(failed_job_id)
                P.logger.error(
                    'Buffered destination preparation failed: group_id=%s '
                    'destination_id=%s job_ids=%s error=%s',
                    group_id, destination_id, failed_job_ids, exc,
                )
                continue
            if dispatcher.worker_queue_stage:
                deferred.append(DispatchDeferred(
                    dispatcher.worker_queue_wait_seconds,
                    destination_id,
                    dispatcher.worker_queue_stage,
                    action_attempts=max(retry_counts.values(), default=0),
                    reason=dispatcher.worker_queue_reason,
                ))
                continue

            target_specs.append({
                'destination': destination,
                'jobs': active_jobs,
                'retry_counts': retry_counts,
                'buffer_enabled': buffer_enabled,
            })

        if len(plan_group['destinations']) > 1:
            plan_group_job_ids = {
                int(job['id'])
                for spec in target_specs
                for job in spec['jobs']
            }
            for job in jobs:
                if int(job['id']) in plan_group_job_ids:
                    set_dispatch_job_progress(
                        job['id'],
                        worker_id,
                        int(plan_group['destinations'][0]['id']),
                        'PARALLEL',
                    )

            with ThreadPoolExecutor(
                max_workers=min(
                    max(1, len(target_specs)),
                    _PARALLEL_DESTINATION_MAX_WORKERS,
                ),
                thread_name_prefix='gds-dispatch-batch-parallel',
            ) as executor:
                futures = {
                    executor.submit(
                        _run_batch_destination_action,
                        spec['destination'],
                        spec['jobs'],
                        spec['retry_counts'],
                        worker_id,
                        spec['buffer_enabled'],
                        len(target_specs) == 1,
                    ): spec
                    for spec in target_specs
                }
                for future in as_completed(futures):
                    spec = futures[future]
                    try:
                        results_by_job, step_deferred, step_errors = future.result()
                    except Exception as exc:
                        if is_transient_database_error(exc):
                            raise
                        for failed_job in spec['jobs']:
                            failed_job_id = int(failed_job['id'])
                            batch_errors[failed_job_id] = exc
                            plan_group_failed_job_ids.add(failed_job_id)
                        continue
                    deferred.extend(step_deferred)
                    for failed_job_id, error in step_errors:
                        batch_errors[failed_job_id] = error
                        plan_group_failed_job_ids.add(failed_job_id)
                        P.logger.error(
                            'Buffered dispatch action failed: group_id=%s '
                            'destination_id=%s job_id=%s error=%s',
                            group_id, spec['destination']['id'],
                            failed_job_id, error,
                        )
                    for job_id, result in results_by_job.items():
                        if result and result.get('status') != 'SUCCESS':
                            plan_group_failed_job_ids.add(job_id)
                            P.logger.error(
                                'Parallel destination failed: group_id=%s '
                                'destination_id=%s job_id=%s',
                                group_id, spec['destination']['id'], job_id,
                            )
        elif target_specs:
            spec = target_specs[0]
            for job in spec['jobs']:
                set_dispatch_job_progress(
                    job['id'],
                    worker_id,
                    int(spec['destination']['id']),
                    RATE_LIMIT_EXECUTION_STAGE,
                )
            results_by_job, step_deferred, step_errors = (
                _run_batch_destination_action(
                    spec['destination'],
                    spec['jobs'],
                    spec['retry_counts'],
                    worker_id,
                    spec['buffer_enabled'],
                    True,
                )
            )
            deferred.extend(step_deferred)
            for failed_job_id, error in step_errors:
                batch_errors[failed_job_id] = error
                plan_group_failed_job_ids.add(failed_job_id)
                P.logger.error(
                    'Buffered dispatch action failed: group_id=%s '
                    'destination_id=%s job_id=%s error=%s',
                    group_id, spec['destination']['id'], failed_job_id, error,
                )
            for job_id, result in results_by_job.items():
                if result and result.get('status') != 'SUCCESS':
                    plan_group_failed_job_ids.add(job_id)

        if deferred:
            deferred_item = min(deferred, key=lambda item: item.wait_seconds)
            if batch_errors:
                first_error = next(iter(batch_errors.values()))
                raise DispatchBatchOutcomeError(
                    batch_errors, deferred_item,
                ) from first_error
            raise deferred_item

        stopped_job_ids.update(plan_group_failed_job_ids)
        for job_id in plan_group_failed_job_ids:
            P.logger.error(
                'Stopping buffered group execution after execution-plan order failure: '
                'group_id=%s order=%s job_id=%s',
                group_id, plan_group['order'], job_id,
            )

    for job in jobs:
        set_dispatch_job_progress(job['id'], worker_id, None, 'GROUP')

    if batch_errors:
        first_error = next(iter(batch_errors.values()))
        raise DispatchBatchOutcomeError(batch_errors) from first_error


def run_dispatch_group(
    group_id: int, fp_item_id: int | None,
    item_override: dict[str, Any], raw_data: dict[str, Any],
    start_destination_id: int | None = None,
    destination_ids: list[int] | None = None,
    destination_orders: dict[str, Any] | None = None,
    job_id: int | None = None, worker_id: str | None = None,
    retry_destination_id: int | None = None,
    action_attempts: int = 0,
) -> list[dict[str, Any]]:
    """그룹의 실행 계획을 처리하고 병렬 동작의 미완료 작업부터 재개한다."""
    if job_id is not None:
        # 기존 재개 위치는 인자로 보존하고, 준비 과정에서의 오류가 과거 동작에
        # 귀속되지 않도록 DB 진행 위치만 초기화한다.
        set_dispatch_job_progress(job_id, worker_id, None, 'GROUP')
    destinations = _resolve_group_destinations(group_id, destination_ids)
    plan = _build_plan(destinations, destination_orders, start_destination_id)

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
    presets = get_destination_presets()
    for plan_group in plan:
        if job_id is not None:
            # 이전 순서의 마지막 동작 ID를 다음 순서의 준비 오류로 오인하지 않는다.
            set_dispatch_job_progress(job_id, worker_id, None, 'GROUP')
        plan_group_destinations = plan_group['destinations']
        active_destinations = []
        plan_group_failed = False
        retry_counts = {}
        for destination in plan_group_destinations:
            destination_id = int(destination['id'])
            previous_result = completed_destination_statuses.get(destination_id)
            if previous_result is not None:
                if previous_result[0] == 'SUCCESS':
                    continue
                if not is_retryable_response({
                    'status': previous_result[0],
                    'status_code': previous_result[1],
                }):
                    plan_group_failed = True
                    continue

            active_destinations.append(destination)
            retry_counts[destination_id] = max(
                action_attempts if destination_id == retry_destination_id else 0,
                transient_attempt_counts.get(destination_id, 0),
            )

        if active_destinations:
            if len(plan_group_destinations) > 1:
                if job_id is not None:
                    set_dispatch_job_progress(
                        job_id, worker_id, int(plan_group_destinations[0]['id']), 'PARALLEL',
                    )
                plan_group_results = _run_parallel_destination_plan_group(
                    active_destinations,
                    fp_item_id,
                    item_override,
                    raw_data,
                    job_id,
                    worker_id,
                    retry_counts,
                )
            else:
                destination = active_destinations[0]
                dispatcher = get_dispatcher(destination, presets)
                if job_id is not None and dispatcher.worker_queue_stage:
                    raise DispatchDeferred(
                        dispatcher.worker_queue_wait_seconds,
                        int(destination['id']),
                        dispatcher.worker_queue_stage,
                        action_attempts=retry_counts.get(int(destination['id']), 0),
                        reason=dispatcher.worker_queue_reason,
                    )
                if job_id is not None:
                    set_dispatch_job_progress(
                        job_id, worker_id, int(destination['id']), RATE_LIMIT_EXECUTION_STAGE,
                    )
                result = run_single_dispatch(
                    fp_item_id=fp_item_id,
                    destination_id=int(destination['id']),
                    item_override=item_override,
                    raw_override=raw_data,
                    job_id=job_id,
                    worker_id=worker_id,
                    retry_count=retry_counts.get(int(destination['id']), 0),
                )
                if result is None:
                    raise RuntimeError(
                        '실행 동작 결과가 없습니다. '
                        f'group_id={group_id}, destination_id={destination["id"]}'
                    )
                plan_group_results = [result]

            for result in plan_group_results:
                result.pop('context_data', None)
                results.append(result)
                if result.get('status') != 'SUCCESS':
                    plan_group_failed = True

        if plan_group_failed:
            P.logger.error(
                'Stopping group execution after execution-plan order failure: '
                'group_id=%s order=%s destination_ids=%s',
                group_id,
                plan_group['order'],
                [int(destination['id']) for destination in plan_group_destinations],
            )
            break

    if job_id is not None:
        set_dispatch_job_progress(job_id, worker_id, None, 'GROUP')
    return results
