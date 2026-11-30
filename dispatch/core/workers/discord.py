"""Discord 전용 작업 실행 및 순차 대기열 처리."""

from datetime import datetime
from threading import Event, Thread
from typing import Any

from sqlalchemy import desc, or_

from ...persistence.models import ModelFPDispatchJob, ModelFPDispatchLog
from ....setup import F, P, db
from ...destinations.discord.dispatcher import (
    DiscordDispatcher,
    get_discord_global_wait_seconds,
)
from ...domain.status import DISCORD_QUEUE_STAGE
from ..runner import run_buffered_dispatch_batch, run_single_dispatch
from ..settings import get_dispatch_max_retries
from ...policies.rate_limit import (
    RETRYABLE_STATUS_CODES,
    RETRYABLE_STATUSES,
    is_retryable_response,
)
from ..queue import (
    DispatchDeferred,
    _claim_dispatch_job,
    _defer_dispatch_job,
    _finish_dispatch_job,
    _dispatch_job_heartbeat,
)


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


def _execute_discord_dispatch_job(job: dict[str, Any], worker_id: str) -> None:
    """Discord 공용 큐에서 단건 또는 같은 폴더의 embed 배치를 전송한다."""
    batch_jobs = job.get('batch_jobs') or [job]
    heartbeat_stops = []
    heartbeats = []
    for batch_job in batch_jobs:
        heartbeat_stop = Event()
        heartbeat = Thread(
            target=_dispatch_job_heartbeat,
            args=(batch_job['id'], worker_id, heartbeat_stop),
            name=f'gds-discord-destination-lease-{batch_job["id"]}',
            daemon=True,
        )
        heartbeat.start()
        heartbeat_stops.append(heartbeat_stop)
        heartbeats.append(heartbeat)

    try:
        destination_id = job.get('current_destination_id')
        if destination_id is None:
            raise RuntimeError('Discord 큐 작업에 destination_id가 없습니다.')

        completed_jobs = []
        active_jobs = []
        transient_counts = {}
        for batch_job in batch_jobs:
            with F.app.app_context():
                last_log_row = db.session.query(
                    ModelFPDispatchLog.status,
                    ModelFPDispatchLog.status_code,
                ).filter(
                    ModelFPDispatchLog.job_id == batch_job['id'],
                    ModelFPDispatchLog.destination_id == destination_id,
                ).order_by(desc(ModelFPDispatchLog.id)).first()
                transient_count = db.session.query(ModelFPDispatchLog).filter(
                    ModelFPDispatchLog.job_id == batch_job['id'],
                    ModelFPDispatchLog.destination_id == destination_id,
                    or_(
                        ModelFPDispatchLog.status_code.in_(RETRYABLE_STATUS_CODES),
                        ModelFPDispatchLog.status.in_(RETRYABLE_STATUSES),
                    ),
                ).count()

            max_retries = get_dispatch_max_retries()
            last_log_is_transient = (
                last_log_row is not None
                and is_retryable_response({
                    'status': last_log_row.status,
                    'status_code': last_log_row.status_code,
                })
            )
            if last_log_row is not None and (
                not last_log_is_transient or transient_count > max_retries
            ):
                completed_jobs.append(batch_job)
            else:
                active_jobs.append(batch_job)
                transient_counts[batch_job['id']] = transient_count

        if active_jobs:
            if job.get('buffered'):
                run_buffered_dispatch_batch(
                    active_jobs,
                    destination_id,
                    retry_count=max(
                        [int(item.get('action_attempts') or 0) for item in active_jobs]
                        + [transient_counts.get(item['id'], 0) for item in active_jobs]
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

        for batch_job in batch_jobs:
            if not _resume_discord_dispatch_job(batch_job, worker_id):
                P.logger.warning(
                    'Could not resume Discord job=%s; worker lease is no longer owned',
                    batch_job['id'],
                )
    except DispatchDeferred as deferred:
        for batch_job in batch_jobs:
            try:
                discord_deferred = DispatchDeferred(
                    deferred.wait_seconds,
                    deferred.destination_id,
                    DISCORD_QUEUE_STAGE,
                    action_attempts=deferred.action_attempts,
                    reason=deferred.reason,
                )
                _defer_dispatch_job(batch_job, worker_id, discord_deferred)
            except Exception:
                P.logger.exception(
                    'Failed to defer Discord job=%s', batch_job['id'],
                )
    except Exception as exc:
        P.logger.exception(
            'Discord batch job failed: jobs="%s"',
            ' '.join(str(item['id']) for item in batch_jobs),
        )
        for batch_job in batch_jobs:
            try:
                _finish_dispatch_job(batch_job, worker_id, error=exc)
            except Exception:
                P.logger.exception(
                    'Failed to update Discord job status: job_id=%s',
                    batch_job['id'],
                )
    finally:
        for heartbeat_stop in heartbeat_stops:
            heartbeat_stop.set()
        for heartbeat in heartbeats:
            heartbeat.join(timeout=1)


def _discord_dispatch_worker_loop(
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
            job = _claim_dispatch_job(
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
