"""GDS Dispatch 공용 및 Discord 전용 작업자 실행."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Event, Lock, Thread
from typing import Any

from sqlalchemy import or_

from ....model import ModelFPItem
from ...persistence.models import ModelFPDispatchJob
from ....setup import F, P, db
from ...destinations.discord.dispatcher import DiscordDispatcher
from .discord import _discord_dispatch_worker_loop
from ..dispatch import dispatch_event
from ..orchestrator import (
    DispatchBatchOutcomeError,
    _run_dispatch_group,
    _run_dispatch_group_batch,
)
from ..queue import (
    DispatchDeferred,
    _claim_dispatch_job,
    _defer_dispatch_job,
    _finish_dispatch_job,
    _dispatch_job_heartbeat,
)


_DISPATCH_MAX_WORKERS = 4
_DISCORD_DISPATCH_WORKERS = DiscordDispatcher.worker_count
_DISPATCH_POLL_INTERVAL = 1
_DISPATCH_RECONCILE_INTERVAL = 30
_DISPATCH_THREAD_POOL = None
_DISPATCH_STOP_EVENT = None
_DISPATCH_MANAGER_LOCK = Lock()


def _execute_dispatch_job(job: dict[str, Any], worker_id: str) -> None:
    """Dispatch 작업 또는 같은 폴더의 배치 작업을 실행한다."""
    batch_jobs = job.get('batch_jobs') or [job]
    heartbeat_stops = []
    heartbeats = []
    for batch_job in batch_jobs:
        heartbeat_stop = Event()
        heartbeat = Thread(
            target=_dispatch_job_heartbeat,
            args=(batch_job['id'], worker_id, heartbeat_stop),
            name=f'gds-dispatch-lease-{batch_job["id"]}',
            daemon=True,
        )
        heartbeat.start()
        heartbeat_stops.append(heartbeat_stop)
        heartbeats.append(heartbeat)

    try:
        if job.get('buffered'):
            _run_dispatch_group_batch(batch_jobs, worker_id)
        else:
            current_destination_id = job.get('current_destination_id')
            _run_dispatch_group(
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
            _finish_dispatch_job(batch_job, worker_id)
    except DispatchBatchOutcomeError as outcome:
        for batch_job in batch_jobs:
            job_id = int(batch_job['id'])
            try:
                if outcome.deferred is not None:
                    # 같은 실행 순서의 다른 동작이 대기 중이면 오류 작업도 함께 보류한다.
                    # 재개 시 미완료 동작을 다시 확인한 뒤 최종 실패 여부를 결정한다.
                    _defer_dispatch_job(
                        batch_job, worker_id, outcome.deferred,
                    )
                else:
                    _finish_dispatch_job(
                        batch_job,
                        worker_id,
                        error=outcome.errors.get(job_id),
                    )
            except Exception:
                P.logger.exception(
                    'Failed to finalize buffered job=%s', job_id,
                )
    except DispatchDeferred as deferred:
        for batch_job in batch_jobs:
            try:
                _defer_dispatch_job(batch_job, worker_id, deferred)
            except Exception:
                P.logger.exception(
                    'Failed to defer job=%s', batch_job['id'],
                )
    except Exception as exc:
        P.logger.exception(
            'Batch job failed: jobs="%s"',
            ' '.join(str(item['id']) for item in batch_jobs),
        )
        for batch_job in batch_jobs:
            try:
                _finish_dispatch_job(batch_job, worker_id, error=exc)
            except Exception:
                P.logger.exception(
                    'Failed to update job status: job_id=%s', batch_job['id'],
                )
    finally:
        for heartbeat_stop in heartbeat_stops:
            heartbeat_stop.set()
        for heartbeat in heartbeats:
            heartbeat.join(timeout=1)


def _dispatch_worker_loop(stop_event: Event, worker_id: str) -> None:
    """일반 Dispatch 작업 대기열을 지속해서 처리한다."""
    P.logger.info('Dispatch worker started: %s', worker_id)

    while not stop_event.is_set():
        try:
            job = _claim_dispatch_job(worker_id)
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
    global _DISPATCH_THREAD_POOL, _DISPATCH_STOP_EVENT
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
        if _DISPATCH_THREAD_POOL is not None and _DISPATCH_STOP_EVENT is not None:
            if not _DISPATCH_STOP_EVENT.is_set():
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
            thread_pool.submit(_discord_dispatch_worker_loop, stop_event, worker_id, _DISPATCH_POLL_INTERVAL)

    P.logger.info(
        'Started DB-backed Dispatch ThreadPool '
        '(workers=%s, discord_workers=%s, poll_interval=%ss, pending=%s, running=%s)',
        _DISPATCH_MAX_WORKERS, _DISCORD_DISPATCH_WORKERS,
        _DISPATCH_POLL_INTERVAL, pending_count, running_count,
    )
    Thread(
        target=_reconcile_pending_dispatch_items,
        args=(stop_event,),
        name='gds-dispatch-reconcile',
        daemon=True,
    ).start()


def stop_dispatch_workers() -> None:
    """새 작업 선점을 중단한다. 실행 중인 작업은 완료 또는 lease 복구가 가능하다."""
    global _DISPATCH_THREAD_POOL, _DISPATCH_STOP_EVENT
    with _DISPATCH_MANAGER_LOCK:
        stop_event = _DISPATCH_STOP_EVENT
        thread_pool = _DISPATCH_THREAD_POOL
        _DISPATCH_STOP_EVENT = None
        _DISPATCH_THREAD_POOL = None
        if stop_event is not None:
            stop_event.set()
        if thread_pool is not None:
            thread_pool.shutdown(wait=False, cancel_futures=False)


def _reconcile_pending_dispatch_items(stop_event: Event) -> None:
    """미접수 이벤트 재접수와 고아 Dispatch 이력 정리를 주기적으로 수행한다."""
    while not stop_event.is_set():
        last_id = 0
        try:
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
