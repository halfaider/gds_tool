"""GDS Dispatch 공용 및 Discord 전용 작업자 실행."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Event, Lock, Thread
from typing import Any

from sqlalchemy import or_

from ....model import ModelFPItem
from ....setup import F, P, db
from ...destinations.discord.dispatcher import DiscordDispatcher
from ...persistence.models import ModelFPDispatchJob
from ...persistence.transaction import is_transient_database_error
from ..ingress import dispatch_event
from ..orchestrator import (
    DispatchBatchOutcomeError,
    run_dispatch_group,
    run_dispatch_group_batch,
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
    retry_pending_dispatch_job_post_commit_hooks,
)
from .discord import discord_dispatch_worker_loop

_DISPATCH_MAX_WORKERS = 4
_DISCORD_DISPATCH_WORKERS = DiscordDispatcher.worker_count
_DISPATCH_POLL_INTERVAL = 1
_DISPATCH_RECONCILE_INTERVAL = 30
_DISPATCH_THREAD_POOL = None
_DISPATCH_STOP_EVENT = None
_DISPATCH_RECONCILE_THREAD = None
_DISPATCH_MANAGER_LOCK = Lock()


def _defer_dispatch_job_safely(
    job: dict[str, Any],
    worker_id: str,
    deferred: DispatchDeferred,
) -> None:
    """한 Job의 보류 처리 오류를 롤백하고 같은 배치의 다음 Job을 계속한다."""
    job_id = int(job['id'])
    try:
        with F.app.app_context():
            db.session.rollback()
        defer_dispatch_job(job, worker_id, deferred)
    except Exception:
        with F.app.app_context():
            db.session.rollback()
        P.logger.exception('Failed to defer dispatch job=%s', job_id)


def _release_dispatch_job_safely(
    job: dict[str, Any],
    worker_id: str,
) -> None:
    """Lease를 보유한 미실행 Job만 실패 처리하지 않고 재대기시킨다."""
    job_id = int(job['id'])
    try:
        with F.app.app_context():
            db.session.rollback()
        release_dispatch_job_after_ownership_loss(job, worker_id)
    except Exception:
        with F.app.app_context():
            db.session.rollback()
        P.logger.exception(
            'Failed to release dispatch job after lease ownership loss: job=%s',
            job_id,
        )


def _execute_dispatch_job(job: dict[str, Any], worker_id: str) -> None:
    """Dispatch 작업 또는 같은 폴더의 배치 작업을 실행한다."""
    batch_jobs = job.get('batch_jobs') or [job]
    heartbeat_stop = Event()
    heartbeat = Thread(
        target=dispatch_jobs_heartbeat,
        args=(
            [int(batch_job['id']) for batch_job in batch_jobs],
            worker_id,
            heartbeat_stop,
        ),
        name=f'gds-dispatch-lease-batch-{job["id"]}',
        daemon=True,
    )
    heartbeat.start()

    try:
        if job.get('buffered'):
            run_dispatch_group_batch(batch_jobs, worker_id)
        else:
            current_destination_id = job.get('current_destination_id')
            run_dispatch_group(
                job['group_id'],
                job['fp_item_id'],
                job['item_data'],
                job['raw_data'],
                start_destination_id=current_destination_id or job['start_destination_id'],
                destination_ids=job.get('destination_ids'),
                destination_orders=job.get('destination_orders'),
                job_id=job['id'],
                worker_id=worker_id,
                retry_destination_id=current_destination_id,
                action_attempts=job.get('action_attempts', 0),
            )
        for batch_job in batch_jobs:
            finalize_dispatch_job_safely(batch_job, worker_id)
    except DispatchBatchOutcomeError as outcome:
        if any(
            is_transient_database_error(error)
            for error in outcome.errors.values()
        ):
            with F.app.app_context():
                db.session.rollback()
            try:
                retry_dispatch_jobs_after_database_error(
                    batch_jobs, worker_id, error=next(
                        error for error in outcome.errors.values()
                        if is_transient_database_error(error)
                    ),
                )
            except Exception:
                with F.app.app_context():
                    db.session.rollback()
                P.logger.exception(
                    'Could not requeue Dispatch batch after database failure: jobs=%s',
                    [int(item['id']) for item in batch_jobs],
                )
            return
        ownership_errors = [
            error for error in outcome.errors.values()
            if isinstance(error, DispatchLeaseOwnershipError)
        ]
        lost_job_ids = {
            job_id
            for error in ownership_errors
            for job_id in error.job_ids
        }
        for batch_job in batch_jobs:
            job_id = int(batch_job['id'])
            try:
                if job_id in lost_job_ids:
                    continue
                if outcome.deferred is not None:
                    # 같은 실행 순서의 다른 동작이 대기 중이면 오류 작업도 함께 보류한다.
                    # 재개 시 미완료 동작을 다시 확인한 뒤 최종 실패 여부를 결정한다.
                    _defer_dispatch_job_safely(
                        batch_job, worker_id, outcome.deferred,
                    )
                elif ownership_errors and any(
                    isinstance(error, DispatchLeaseOwnershipError)
                    for error in outcome.errors.values()
                ):
                    # 개별 병렬 실행에서 Lease가 끊긴 경우 해당 단계의
                    # 나머지 작업을 실패 처리하지 않고 로그 기준으로 재개한다.
                    action_error = outcome.errors.get(job_id)
                    if action_error is not None and not isinstance(
                        action_error, DispatchLeaseOwnershipError,
                    ):
                        finalize_dispatch_job_safely(
                            batch_job, worker_id, error=action_error,
                        )
                    else:
                        _release_dispatch_job_safely(batch_job, worker_id)
                else:
                    finalize_dispatch_job_safely(
                        batch_job, worker_id, error=outcome.errors.get(job_id),
                    )
            except Exception:
                P.logger.exception(
                    'Failed to finalize buffered job=%s', job_id,
                )
    except DispatchDeferred as deferred:
        for batch_job in batch_jobs:
            _defer_dispatch_job_safely(batch_job, worker_id, deferred)
    except DispatchLeaseOwnershipError as ownership_error:
        lost_job_ids = set(ownership_error.job_ids)
        P.logger.warning(
            'Dispatch batch lost lease ownership: lost_job_ids=%s worker=%s',
            sorted(lost_job_ids), worker_id,
        )
        for batch_job in batch_jobs:
            if int(batch_job['id']) in lost_job_ids:
                continue
            _release_dispatch_job_safely(batch_job, worker_id)
    except Exception as exc:
        if is_transient_database_error(exc):
            with F.app.app_context():
                db.session.rollback()
            try:
                retry_dispatch_jobs_after_database_error(
                    batch_jobs, worker_id, error=exc,
                )
            except Exception:
                with F.app.app_context():
                    db.session.rollback()
                P.logger.exception(
                    'Could not requeue Dispatch batch after database failure: jobs=%s',
                    [int(item['id']) for item in batch_jobs],
                )
            return
        P.logger.exception(
            'Batch job failed: jobs="%s"',
            ' '.join(str(item['id']) for item in batch_jobs),
        )
        for batch_job in batch_jobs:
            finalize_dispatch_job_safely(batch_job, worker_id, error=exc)
    finally:
        heartbeat_stop.set()
        heartbeat.join(timeout=1)


def _dispatch_worker_loop(stop_event: Event, worker_id: str) -> None:
    """일반 Dispatch 작업 대기열을 지속해서 처리한다."""
    P.logger.info('Dispatch worker started: %s', worker_id)

    while not stop_event.is_set():
        try:
            job = claim_dispatch_job(worker_id)
        except Exception:
            with F.app.app_context():
                db.session.rollback()
            P.logger.exception('Dispatch job claim failed')
            stop_event.wait(_DISPATCH_POLL_INTERVAL)
            continue

        if job is None:
            stop_event.wait(_DISPATCH_POLL_INTERVAL)
            continue
        try:
            _execute_dispatch_job(job, worker_id)
        except Exception:
            P.logger.exception('Dispatch worker loop error: worker=%s', worker_id)
            stop_event.wait(_DISPATCH_POLL_INTERVAL)
    P.logger.info('Dispatch worker stopped: %s', worker_id)


def start_dispatch_workers() -> None:
    """고정 개수의 작업자를 시작한다. 실제 대기 작업은 모두 DB에 저장된다."""
    global _DISPATCH_THREAD_POOL, _DISPATCH_STOP_EVENT, _DISPATCH_RECONCILE_THREAD
    try:
        with F.app.app_context():
            pending_count = db.session.query(ModelFPDispatchJob).filter(
                ModelFPDispatchJob.status == 'PENDING'
            ).count()
            running_count = db.session.query(ModelFPDispatchJob).filter(
                ModelFPDispatchJob.status == 'RUNNING'
            ).count()
    except Exception as exc:
        with F.app.app_context():
            db.session.rollback()
        P.logger.error(
            'Cannot start dispatch workers; queue table unavailable: %s', exc,
        )
        return

    with _DISPATCH_MANAGER_LOCK:
        if (
            _DISPATCH_THREAD_POOL is not None
            and _DISPATCH_STOP_EVENT is not None
            and not _DISPATCH_STOP_EVENT.is_set()
        ):
            return

        stop_event = Event()
        thread_pool = ThreadPoolExecutor(
            max_workers=_DISPATCH_MAX_WORKERS + _DISCORD_DISPATCH_WORKERS,
            thread_name_prefix='gds-dispatch',
        )
        _DISPATCH_STOP_EVENT = stop_event
        _DISPATCH_THREAD_POOL = thread_pool
        for index in range(_DISPATCH_MAX_WORKERS):
            worker_id = f'{uuid.uuid4().hex}:general:{index + 1}'
            thread_pool.submit(_dispatch_worker_loop, stop_event, worker_id)
        for index in range(_DISCORD_DISPATCH_WORKERS):
            worker_id = f'{uuid.uuid4().hex}:discord:{index + 1}'
            thread_pool.submit(discord_dispatch_worker_loop, stop_event, worker_id, _DISPATCH_POLL_INTERVAL)
        reconcile_thread = Thread(
            target=_reconcile_pending_dispatch_items,
            args=(stop_event,),
            name='gds-dispatch-reconcile',
            daemon=True,
        )
        _DISPATCH_RECONCILE_THREAD = reconcile_thread
        reconcile_thread.start()

    P.logger.info(
        'Started DB-backed Dispatch ThreadPool '
        '(workers=%s, discord_workers=%s, poll_interval=%ss, pending=%s, running=%s)',
        _DISPATCH_MAX_WORKERS, _DISCORD_DISPATCH_WORKERS,
        _DISPATCH_POLL_INTERVAL, pending_count, running_count,
    )
def stop_dispatch_workers() -> None:
    """새 작업 선점을 중단한다. 실행 중인 작업은 완료 또는 lease 복구가 가능하다."""
    global _DISPATCH_THREAD_POOL, _DISPATCH_STOP_EVENT, _DISPATCH_RECONCILE_THREAD
    with _DISPATCH_MANAGER_LOCK:
        stop_event = _DISPATCH_STOP_EVENT
        thread_pool = _DISPATCH_THREAD_POOL
        reconcile_thread = _DISPATCH_RECONCILE_THREAD
        _DISPATCH_STOP_EVENT = None
        _DISPATCH_THREAD_POOL = None
        _DISPATCH_RECONCILE_THREAD = None
        if stop_event is not None:
            stop_event.set()
        if thread_pool is not None:
            # wait=False로 즉시 재시작하면 아직 실행 중인 구 워커와 새 워커가 공존한다.
            thread_pool.shutdown(wait=True, cancel_futures=False)
        if reconcile_thread is not None and reconcile_thread.is_alive():
            reconcile_thread.join()


def _reconcile_pending_dispatch_items(stop_event: Event) -> None:
    """미접수 이벤트 재접수와 고아 Dispatch 이력 정리를 주기적으로 수행한다."""
    while not stop_event.is_set():
        last_id = 0
        try:
            recovered_finalizations = retry_pending_dispatch_job_post_commit_hooks()
            if recovered_finalizations:
                P.logger.info(
                    'Recovered Dispatch post-commit hooks: jobs=%s',
                    recovered_finalizations,
                )

            deleted_jobs, deleted_logs = (
                ModelFPItem.cleanup_orphaned_dispatch_history()
            )
            if deleted_jobs or deleted_logs:
                P.logger.info(
                    'Reconciled orphaned Dispatch history: jobs=%s logs=%s',
                    deleted_jobs, deleted_logs,
                )

            while not stop_event.is_set():
                with F.app.app_context():
                    now = datetime.now()
                    items = db.session.query(ModelFPItem).filter(
                        ModelFPItem.dispatch_status == 'PENDING',
                        ModelFPItem.id > last_id,
                        or_(
                            ModelFPItem.dispatch_retry_at.is_(None),
                            ModelFPItem.dispatch_retry_at <= now,
                        ),
                    ).order_by(ModelFPItem.id).limit(100).all()
                    snapshots = [
                        (item.id, item.as_dict(), item.data)

                        for item in items
                    ]
                if not snapshots:
                    break

                for item_id, item_data, raw_data in snapshots:
                    if stop_event.is_set():
                        return
                    try:
                        result = dispatch_event(item_data, raw_data=raw_data)
                        if result.failed_group_ids and not result.retry_scheduled:
                            P.logger.error(
                                'Pending Dispatch event failed without a retry '
                                'reservation: fp_item_id=%s failed_groups=%s',
                                item_id, result.failed_group_ids,
                            )
                    except Exception:
                        P.logger.exception(
                            'Pending Dispatch event ingress failed: fp_item_id=%s',
                            item_id,
                        )
                    finally:
                        last_id = item_id
        except Exception:
            with F.app.app_context():
                db.session.rollback()
            P.logger.exception('Pending Dispatch event recovery failed')
        stop_event.wait(_DISPATCH_RECONCILE_INTERVAL)
