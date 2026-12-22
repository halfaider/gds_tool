"""Discord 전용 작업 실행 및 순차 대기열 처리."""

from datetime import datetime
from threading import Event, Thread
from typing import Any

from sqlalchemy import desc, or_

from ....setup import F, P, db
from ...destinations.discord.dispatcher import (
    DiscordDispatcher,
    get_discord_global_wait_seconds,
)
from ...domain.status import DISCORD_QUEUE_STAGE
from ...persistence.models import ModelFPDispatchJob, ModelFPDispatchLog
from ...persistence.transaction import is_transient_database_error
from ...policies.rate_limit import (
    RETRYABLE_STATUS_CODES,
    RETRYABLE_STATUSES,
    is_retryable_response,
)
from ..queue import claim_dispatch_job
from ..queue_lifecycle import (
    DispatchDeferred,
    DispatchLeaseOwnershipError,
    defer_dispatch_job,
    dispatch_jobs_heartbeat,
    finalize_dispatch_job_safely,
    release_dispatch_job_after_ownership_loss,
    retry_dispatch_jobs_after_database_error,
)
from ..runner import run_buffered_dispatch_batch, run_single_dispatch
from ..settings import get_dispatch_max_retries


def _resume_discord_dispatch_job(job: dict[str, Any], worker_id: str) -> bool:
    """Discord 대기열 작업을 현재 단계부터 이어서 실행한다."""
    now = datetime.now()
    with F.app.app_context():
        updated = db.session.query(ModelFPDispatchJob).filter(
            ModelFPDispatchJob.id == job['id'],
            ModelFPDispatchJob.status == 'RUNNING',
            ModelFPDispatchJob.worker_id == worker_id,
        ).update({
            'status': 'PENDING',
            'worker_id': None,
            'lease_until': None,
            'available_time': now,
            'updated_time': now,
            'completed_time': None,
            'current_destination_id': None,
            'execution_stage': 'GROUP',
            'action_attempts': 0,
            'last_error': None,
        }, synchronize_session=False)
        db.session.commit()
    return updated == 1


def _get_discord_dispatch_action_state(
    job_id: int,
    destination_id: int,
) -> tuple[Any, int]:
    """Discord 실행 동작의 마지막 결과와 일시 오류 누적 횟수를 조회한다."""
    with F.app.app_context():
        last_log = db.session.query(
            ModelFPDispatchLog.status,
            ModelFPDispatchLog.status_code,
        ).filter(
            ModelFPDispatchLog.job_id == job_id,
            ModelFPDispatchLog.destination_id == destination_id,
        ).order_by(desc(ModelFPDispatchLog.id)).first()
        transient_count = db.session.query(ModelFPDispatchLog).filter(
            ModelFPDispatchLog.job_id == job_id,
            ModelFPDispatchLog.destination_id == destination_id,
            or_(
                ModelFPDispatchLog.status_code.in_(RETRYABLE_STATUS_CODES),
                ModelFPDispatchLog.status.in_(RETRYABLE_STATUSES),
            ),
        ).count()
    return last_log, transient_count


def _resume_discord_jobs(
    jobs: list[dict[str, Any]], worker_id: str,
) -> None:
    """완료한 Discord 동작의 작업을 일반 그룹 실행으로 돌려보낸다."""
    for batch_job in jobs:
        job_id = int(batch_job['id'])
        try:
            with F.app.app_context():
                db.session.rollback()
            if not _resume_discord_dispatch_job(batch_job, worker_id):
                P.logger.warning(
                    'Could not resume Discord job=%s; worker lease is no longer owned',
                    job_id,
                )
        except Exception:
            with F.app.app_context():
                db.session.rollback()
            P.logger.exception('Failed to resume Discord job=%s', job_id)


def _finish_discord_jobs(
    jobs: list[dict[str, Any]], worker_id: str,
    error: Exception | None = None,
) -> None:
    """Discord 재시도가 종료된 작업을 최신 이력 기준으로 확정한다."""
    for batch_job in jobs:
        finalize_dispatch_job_safely(batch_job, worker_id, error=error)


def _execute_discord_dispatch_job(job: dict[str, Any], worker_id: str) -> None:
    """Discord 공용 큐에서 단건 또는 같은 폴더의 embed 배치를 전송한다."""
    batch_jobs = job.get('batch_jobs') or [job]
    heartbeat_stop = Event()
    heartbeat = Thread(
        target=dispatch_jobs_heartbeat,
        args=(
            [int(batch_job['id']) for batch_job in batch_jobs],
            worker_id,
            heartbeat_stop,
        ),
        name=f'gds-discord-destination-lease-batch-{job["id"]}',
        daemon=True,
    )
    heartbeat.start()

    try:
        destination_id = job.get('current_destination_id')
        if destination_id is None:
            raise RuntimeError('Discord 큐 작업에 destination_id가 없습니다.')

        max_retries = get_dispatch_max_retries()
        completed_jobs = []
        exhausted_jobs = []
        active_jobs = []
        transient_counts = {}
        for batch_job in batch_jobs:
            last_log, transient_count = _get_discord_dispatch_action_state(
                int(batch_job['id']), int(destination_id),
            )
            last_log_is_transient = (
                last_log is not None
                and is_retryable_response({
                    'status': last_log.status,
                    'status_code': last_log.status_code,
                })
            )
            if last_log is None or last_log_is_transient:
                if last_log_is_transient and transient_count > max_retries:
                    exhausted_jobs.append(batch_job)
                else:
                    active_jobs.append(batch_job)
                    transient_counts[batch_job['id']] = transient_count
            else:
                completed_jobs.append(batch_job)

        deferred = None
        execution_error = None
        ownership_error = None
        if active_jobs:
            try:
                if job.get('buffered'):
                    run_buffered_dispatch_batch(
                        active_jobs,
                        destination_id,
                        retry_count=max(
                            [
                                int(item.get('action_attempts') or 0)
                                for item in active_jobs
                            ] + [
                                transient_counts.get(item['id'], 0)
                                for item in active_jobs
                            ]
                        ),
                        worker_id=worker_id,
                    )
                else:
                    batch_job = active_jobs[0]
                    run_single_dispatch(
                        fp_item_id=batch_job.get('fp_item_id'),
                        destination_id=destination_id,
                        item_override=batch_job.get('item_data'),
                        raw_override=batch_job.get('raw_data'),
                        retry_count=max(
                            batch_job.get('action_attempts', 0),
                            transient_counts.get(batch_job['id'], 0),
                        ),
                        job_id=batch_job['id'],
                        worker_id=worker_id,
                        worker_dispatch=True,
                    )
            except DispatchDeferred as exc:
                deferred = exc
            except DispatchLeaseOwnershipError as exc:
                ownership_error = exc
            except Exception as exc:
                if is_transient_database_error(exc):
                    raise
                execution_error = exc
                P.logger.exception(
                    'Discord batch job failed: jobs="%s"',
                    ' '.join(str(item['id']) for item in active_jobs),
                )

        if (
            deferred is None
            and execution_error is None
            and ownership_error is None
        ):
            # 마지막 허용 요청도 실패했을 수 있으므로 실행 직후 누적 횟수를 다시 확인한다.
            for batch_job in active_jobs:
                last_log, transient_count = _get_discord_dispatch_action_state(
                    int(batch_job['id']), int(destination_id),
                )
                if (
                    last_log is not None
                    and is_retryable_response({
                        'status': last_log.status,
                        'status_code': last_log.status_code,
                    })
                    and transient_count > max_retries
                ):
                    exhausted_jobs.append(batch_job)
                else:
                    completed_jobs.append(batch_job)

        _resume_discord_jobs(completed_jobs, worker_id)
        _finish_discord_jobs(exhausted_jobs, worker_id)

        if deferred is not None:
            discord_deferred = DispatchDeferred(
                deferred.wait_seconds,
                deferred.destination_id,
                DISCORD_QUEUE_STAGE,
                action_attempts=deferred.action_attempts,
                reason=deferred.reason,
            )
            for batch_job in active_jobs:
                try:
                    with F.app.app_context():
                        db.session.rollback()
                    defer_dispatch_job(batch_job, worker_id, discord_deferred)
                except Exception:
                    with F.app.app_context():
                        db.session.rollback()
                    P.logger.exception(
                        'Failed to defer Discord job=%s', batch_job['id'],
                    )
        elif ownership_error is not None:
            lost_job_ids = set(ownership_error.job_ids)
            P.logger.warning(
                'Discord batch lost lease ownership: lost_job_ids=%s worker=%s',
                sorted(lost_job_ids), worker_id,
            )
            # 실행 전 Lease 확인에서 실패했으므로 active_jobs의 외부 요청은
            # 아직 시작되지 않았다. 잃은 Job은 건드리지 않고 현재 소유 중인
            # 형제 Job만 일반 큐에서 재선점할 수 있도록 되돌린다.
            for batch_job in active_jobs:
                job_id = int(batch_job['id'])
                if job_id in lost_job_ids:
                    continue
                try:
                    with F.app.app_context():
                        db.session.rollback()
                    release_dispatch_job_after_ownership_loss(
                        batch_job, worker_id,
                    )
                except Exception:
                    with F.app.app_context():
                        db.session.rollback()
                    P.logger.exception(
                        'Failed to release Discord job after lease ownership loss: '
                        'job=%s',
                        job_id,
                    )
        elif execution_error is not None:
            _finish_discord_jobs(active_jobs, worker_id, error=execution_error)
    except Exception as exc:
        P.logger.exception(
            'Discord batch job failed: jobs="%s"',
            ' '.join(str(item['id']) for item in batch_jobs),
        )
        if is_transient_database_error(exc):
            with F.app.app_context():
                db.session.rollback()
            try:
                retry_dispatch_jobs_after_database_error(
                    batch_jobs,
                    worker_id,
                    pending_stage=DISCORD_QUEUE_STAGE,
                    preserve_destination=True,
                    error=exc,
                )
            except Exception:
                with F.app.app_context():
                    db.session.rollback()
                P.logger.exception(
                    'Could not requeue Discord jobs after database failure: jobs=%s',
                    [int(item['id']) for item in batch_jobs],
                )
            return
        # 앞선 일부 작업이 이미 종료·재개되었더라도 소유권 조건으로 중복 갱신되지 않는다.
        _finish_discord_jobs(batch_jobs, worker_id, error=exc)
    finally:
        heartbeat_stop.set()
        heartbeat.join(timeout=1)


def discord_dispatch_worker_loop(
    stop_event: Event, worker_id: str, poll_interval: float = 1.0,
) -> None:
    """Discord 전용 작업 대기열을 순차 처리한다."""
    P.logger.info('Discord worker started: %s', worker_id)
    while not stop_event.is_set():
        try:
            global_wait = get_discord_global_wait_seconds()
            if global_wait > 0:
                stop_event.wait(min(global_wait, 60.0))
                continue
            job = claim_dispatch_job(
                worker_id,
                queue_policy=DiscordDispatcher.worker_queue_policy,
            )
        except Exception:
            with F.app.app_context():
                db.session.rollback()
            P.logger.exception('Discord job claim failed')
            stop_event.wait(poll_interval)
            continue

        if job is None:
            stop_event.wait(poll_interval)
            continue
        try:
            _execute_discord_dispatch_job(job, worker_id)
        except Exception:
            P.logger.exception('Discord worker loop error: worker=%s', worker_id)
            stop_event.wait(poll_interval)
    P.logger.info('Discord worker stopped: %s', worker_id)
