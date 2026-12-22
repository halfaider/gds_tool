"""Dispatch Job의 Lease와 실행 상태 전이를 관리한다."""

from datetime import datetime, timedelta
from threading import Event, Lock
from time import sleep
from typing import Any

from sqlalchemy import case

from ...model import ModelFPItem
from ...setup import F, P, db
from ..domain.queue import DISPATCH_LEASE_SECONDS
from ..domain.status import (
    DISPATCH_POST_COMMIT_PENDING_FAILURE,
    DISPATCH_POST_COMMIT_PENDING_STAGES,
    DISPATCH_POST_COMMIT_PENDING_SUCCESS,
)
from ..persistence.models import ModelFPDispatchJob, ModelFPDispatchLog
from ..transport.http import format_dispatch_error, mask_sensitive_text
from .buffer import create_buffer_stage_state, normalize_buffer_stage_state
from .events import notify_dispatch_log_updated

_DISPATCH_HEARTBEAT_INTERVAL = 30
_DISPATCH_POST_COMMIT_RETRY_DELAYS = (0.1, 0.2)
_DISPATCH_POST_COMMIT_HOOKS_LOCK = Lock()
_DISPATCH_POST_COMMIT_HOOKS_IN_PROGRESS: set[int] = set()
_DISPATCH_DATABASE_RETRY_DELAY_SECONDS = 2
_DISPATCH_DEFER_REPLAY_WINDOW_SECONDS = 30
_DISPATCH_DEFER_REPLAY_DELAY_TOLERANCE_SECONDS = 2

class DispatchDeferred(Exception):
    """Destination 실행을 일정 시간 뒤 DB 대기열에서 재개하도록 요청한다."""

    def __init__(
        self,
        wait_seconds: float,
        destination_id: int,
        stage: str,
        action_attempts: int = 0,
        reason: str | None = None,
    ) -> None:
        """지연 실행에 필요한 대기 시간과 재개 위치를 보관한다."""
        super().__init__(reason or stage)
        self.wait_seconds = max(0.2, float(wait_seconds or 0.2))
        self.destination_id = int(destination_id)
        self.stage = stage
        self.action_attempts = max(0, int(action_attempts or 0))
        self.reason = str(reason or stage)



class DispatchLeaseOwnershipError(RuntimeError):
    """현재 작업자가 더 이상 소유하지 않는 Job ID를 전달한다."""

    def __init__(self, job_ids: list[int], message: str) -> None:
        self.job_ids = tuple(sorted({int(job_id) for job_id in job_ids}))
        super().__init__(message)



def retry_dispatch_jobs_after_database_error(
    jobs: list[dict[str, Any]],
    worker_id: str,
    *,
    pending_stage: str = 'GROUP',
    preserve_destination: bool = False,
    error: BaseException | None = None,
) -> int:
    """일시 DB 오류로 중단된 현재 Lease 작업을 외부 동작 실패 없이 재대기시킨다."""
    job_ids = sorted({
        int(job['id']) for job in jobs if job.get('id') is not None
    })
    if not job_ids:
        return 0

    now = datetime.now()
    values = {
        'status': 'PENDING',
        'worker_id': None,
        'lease_until': None,
        'available_time': now + timedelta(
            seconds=_DISPATCH_DATABASE_RETRY_DELAY_SECONDS,
        ),
        'completed_time': None,
        'updated_time': now,
        'execution_stage': str(pending_stage or 'GROUP'),
        'last_error': (
            mask_sensitive_text(str(error))[:4000]
            if error is not None else '일시적인 DB 오류로 작업을 재시도합니다.'
        ),
    }
    if not preserve_destination:
        values.update({
            'current_destination_id': None,
            'action_attempts': 0,
        })

    with F.app.app_context():
        updated = db.session.query(ModelFPDispatchJob).filter(
            ModelFPDispatchJob.id.in_(job_ids),
            ModelFPDispatchJob.status == 'RUNNING',
            ModelFPDispatchJob.worker_id == worker_id,
        ).update(values, synchronize_session=False)
        db.session.commit()
    P.logger.warning(
        'Dispatch jobs deferred after transient database failure: '
        'jobs=%s worker=%s updated=%s stage=%s error=%s',
        job_ids, worker_id, updated, pending_stage,
        mask_sensitive_text(str(error))[:500] if error is not None else '',
    )
    return int(updated or 0)



def set_dispatch_job_progress(
    job_id: int | None,
    worker_id: str | None,
    destination_id: int | None,
    stage: str,
) -> None:
    """현재 작업이 소유한 실행 동작과 내부 실행 상태를 갱신한다."""
    if job_id is None or worker_id is None:
        return
    now = datetime.now()
    with F.app.app_context():
        updated = db.session.query(ModelFPDispatchJob).filter(
            ModelFPDispatchJob.id == job_id,
            ModelFPDispatchJob.status == 'RUNNING',
            ModelFPDispatchJob.worker_id == worker_id,
        ).update({
            'action_attempts': case(
                (
                    ModelFPDispatchJob.current_destination_id.is_distinct_from(
                        destination_id,
                    ),
                    0,
                ),
                else_=ModelFPDispatchJob.action_attempts,
            ),
            'current_destination_id': destination_id,
            'execution_stage': stage,
            'updated_time': now,
        }, synchronize_session=False)
        if updated != 1:
            db.session.rollback()
            raise DispatchLeaseOwnershipError(
                [int(job_id)],
                'Destination 작업 소유권을 잃어 내부 실행 상태를 갱신할 수 없습니다. '
                f'job_id={job_id}',
            )
        fp_item_id = db.session.query(ModelFPDispatchJob.fp_item_id).filter(
            ModelFPDispatchJob.id == job_id,
        ).scalar()
        db.session.commit()
    notify_dispatch_log_updated(fp_item_id)



def assert_dispatch_job_ownership(job_id: int, worker_id: str) -> None:
    """실제 Destination 요청 직전에 유효한 Lease 소유권을 원자적으로 갱신한다."""
    now = datetime.now()
    with F.app.app_context():
        updated = db.session.query(ModelFPDispatchJob).filter(
            ModelFPDispatchJob.id == int(job_id),
            ModelFPDispatchJob.status == 'RUNNING',
            ModelFPDispatchJob.worker_id == worker_id,
        ).update({
            'lease_until': now + timedelta(seconds=DISPATCH_LEASE_SECONDS),
            'updated_time': now,
        }, synchronize_session=False)
        if updated != 1:
            db.session.rollback()
            raise DispatchLeaseOwnershipError(
                [int(job_id)],
                'Destination 요청 전 작업 소유권을 확인하지 못했습니다. '
                f'job_id={job_id}',
            )
        db.session.commit()



def record_discord_embed_progress(
    job_id: int,
    worker_id: str,
    destination_id: int,
    fingerprint: str,
    completed_indices: list[int],
) -> list[int]:
    """성공한 Discord embed 순번을 현재 Job의 Lease와 함께 영속화한다."""
    normalized_fingerprint = str(fingerprint or '').strip().lower()
    if not normalized_fingerprint or any(
        character not in '0123456789abcdef'
        for character in normalized_fingerprint
    ):
        raise ValueError('Discord 배치 진행 상태 지문 형식이 올바르지 않습니다.')
    progress_key = f'{int(destination_id)}:{normalized_fingerprint}'
    with F.app.app_context():
        row = db.session.query(ModelFPDispatchJob).filter(
            ModelFPDispatchJob.id == int(job_id),
            ModelFPDispatchJob.status == 'RUNNING',
            ModelFPDispatchJob.worker_id == worker_id,
            ModelFPDispatchJob.current_destination_id == int(destination_id),
        ).with_for_update().first()
        if row is None:
            db.session.rollback()
            raise DispatchLeaseOwnershipError(
                [int(job_id)],
                'Discord 배치 진행 상태를 저장하기 전에 작업 소유권을 잃었습니다. '
                f'job_id={job_id}',
            )

        buffer_state = dict(row.buffer_state or {})
        internal_key = next((
            key for key, value in buffer_state.items()
            if isinstance(value, dict) and value.get('_dispatch_internal') is True
        ), None)
        if internal_key is None:
            occupied_orders = {
                int(value) for value in (row.destination_orders or {}).values()
                if isinstance(value, int) and not isinstance(value, bool)
            }
            occupied_keys = {
                int(key) for key in buffer_state
                if str(key).isdigit()
            }
            internal_key = str(max(occupied_orders | occupied_keys, default=-1) + 1)
            now_text = datetime.now().isoformat()
            buffer_state[internal_key] = {
                'batch_started': now_text,
                'debounce_updated': now_text,
                '_dispatch_internal': True,
                'discord_embed_progress': {},
            }

        internal_state = dict(buffer_state[internal_key])
        progress_map = dict(internal_state.get('discord_embed_progress') or {})
        previous = progress_map.get(progress_key) or []
        if not isinstance(previous, list):
            db.session.rollback()
            raise RuntimeError(  # noqa: TRY004 - 저장된 진행 상태 손상은 입력 타입 오류가 아니다.
                f'Discord 배치 진행 상태가 손상되었습니다: job_id={job_id}'
            )
        indices = {
            int(index) for index in previous
            if isinstance(index, int) and not isinstance(index, bool) and index >= 0
        }
        indices.update(
            int(index) for index in completed_indices
            if isinstance(index, int) and not isinstance(index, bool) and index >= 0
        )
        completed = sorted(indices)
        progress_map[progress_key] = completed
        internal_state['discord_embed_progress'] = progress_map
        buffer_state[internal_key] = internal_state
        row.buffer_state = buffer_state
        row.updated_time = datetime.now()
        db.session.commit()
    return completed



def prepare_dispatch_buffer_plan_order_state(
    jobs: list[dict[str, Any]],
    worker_id: str,
    order: int,
) -> dict[str, str]:
    """실행 계획 순서의 Batch·Debounce 기준 시각을 복원하거나 최초 생성한다."""
    now = datetime.now()
    order_key = str(int(order))
    existing_states = [
        normalize_buffer_stage_state(
            (job.get('buffer_state') or {}).get(order_key),
            job.get('created_time') or now,
        )
        for job in jobs
        if (job.get('buffer_state') or {}).get(order_key)
    ]
    if existing_states:
        batch_started = min(
            datetime.fromisoformat(state['batch_started'])
            for state in existing_states
        )
        debounce_updated = max(
            datetime.fromisoformat(state['debounce_updated'])
            for state in existing_states
        )
    else:
        batch_started = now
        debounce_updated = now
    state = create_buffer_stage_state(batch_started, debounce_updated)

    job_ids = [int(job['id']) for job in jobs]
    with F.app.app_context():
        rows = db.session.query(ModelFPDispatchJob).filter(
            ModelFPDispatchJob.id.in_(job_ids),
            ModelFPDispatchJob.status == 'RUNNING',
            ModelFPDispatchJob.worker_id == worker_id,
        ).all()
        if len(rows) != len(job_ids):
            owned_ids = {int(row.id) for row in rows}
            lost_job_ids = sorted(set(job_ids) - owned_ids)
            db.session.rollback()
            raise DispatchLeaseOwnershipError(
                lost_job_ids,
                '버퍼 실행 계획을 준비하는 중 작업 Lease 소유권을 잃었습니다. '
                f'job_ids={lost_job_ids}',
            )
        for row in rows:
            buffer_state = dict(row.buffer_state or {})
            buffer_state[order_key] = state
            row.buffer_state = buffer_state
        db.session.commit()

    for job in jobs:
        buffer_state = dict(job.get('buffer_state') or {})
        buffer_state[order_key] = state
        job['buffer_state'] = buffer_state
    return state



def release_dispatch_job_after_ownership_loss(
    job: dict[str, Any],
    worker_id: str,
) -> bool:
    """소유 중인 배치 작업을 실패 처리하지 않고 즉시 재선점 가능 상태로 돌린다."""
    now = datetime.now()
    with F.app.app_context():
        updated = db.session.query(ModelFPDispatchJob).filter(
            ModelFPDispatchJob.id == int(job['id']),
            ModelFPDispatchJob.status == 'RUNNING',
            ModelFPDispatchJob.worker_id == worker_id,
        ).update({
            'status': 'PENDING',
            'worker_id': None,
            'lease_until': None,
            'available_time': now + timedelta(seconds=0.2),
            'completed_time': None,
            'updated_time': now,
            'current_destination_id': None,
            'execution_stage': 'GROUP',
            'action_attempts': 0,
            'last_error': None,
        }, synchronize_session=False)
        db.session.commit()

    if updated:
        notify_dispatch_log_updated(job.get('fp_item_id'))
        if job.get('fp_item_id') is not None:
            ModelFPItem.cleanup_dispatch_history_for_missing_event(
                job['fp_item_id'],
            )
        P.logger.info(
            'Released owned dispatch job for retry after batch lease loss: job=%s',
            job['id'],
        )
        return True

    P.logger.debug(
        'Skipped release of dispatch job no longer owned by worker: job=%s',
        job['id'],
    )
    return False



def _renew_dispatch_job_leases(
    job_ids: list[int],
    worker_id: str,
) -> int:
    """현재 작업자가 소유한 RUNNING 작업들의 lease를 한 번에 갱신한다."""
    normalized_job_ids = sorted({int(job_id) for job_id in job_ids})
    if not normalized_job_ids:
        return 0

    now = datetime.now()
    with F.app.app_context():
        try:
            updated = db.session.query(ModelFPDispatchJob).filter(
                ModelFPDispatchJob.id.in_(normalized_job_ids),
                ModelFPDispatchJob.status == 'RUNNING',
                ModelFPDispatchJob.worker_id == worker_id,
            ).update({
                'lease_until': now + timedelta(seconds=DISPATCH_LEASE_SECONDS),
                'updated_time': now,
            }, synchronize_session=False)
            db.session.commit()
            return updated
        except Exception:
            db.session.rollback()
            raise



def run_dispatch_job_post_commit_hooks(
    event_id: int | None,
    job_id: int | None = None,
    notification_scheduled: bool = False,
) -> None:
    """커밋된 Job 상태를 알리고 고아 정리 후 완료 표식을 남긴다."""
    if job_id is not None:
        job_id = int(job_id)
        with _DISPATCH_POST_COMMIT_HOOKS_LOCK:
            if job_id in _DISPATCH_POST_COMMIT_HOOKS_IN_PROGRESS:
                return
            _DISPATCH_POST_COMMIT_HOOKS_IN_PROGRESS.add(job_id)

    try:
        if (
            not notification_scheduled
            and notify_dispatch_log_updated(event_id) is False
        ):
            raise RuntimeError(
                f'Dispatch 상태 변경 알림 예약에 실패했습니다: event_id={event_id}'
            )
        if event_id is not None:
            ModelFPItem.cleanup_dispatch_history_for_missing_event(
                event_id,
                raise_errors=True,
            )

        if job_id is None:
            return
        with F.app.app_context():
            job_record = db.session.query(
                ModelFPDispatchJob.status,
                ModelFPDispatchJob.execution_stage,
            ).filter(
                ModelFPDispatchJob.id == job_id,
                ModelFPDispatchJob.status.in_(('SUCCESS', 'FAILED')),
                ModelFPDispatchJob.completed_time.isnot(None),
            ).first()
            if job_record is None:
                db.session.rollback()
                return
            if job_record.execution_stage not in DISPATCH_POST_COMMIT_PENDING_STAGES:
                db.session.rollback()
                return
            final_stage = (
                'COMPLETED' if job_record.status == 'SUCCESS' else 'FAILED'
            )
            updated = db.session.query(ModelFPDispatchJob).filter(
                ModelFPDispatchJob.id == job_id,
                ModelFPDispatchJob.status == job_record.status,
                ModelFPDispatchJob.execution_stage == job_record.execution_stage,
            ).update({
                'execution_stage': final_stage,
            }, synchronize_session=False)
            if updated:
                db.session.commit()
            else:
                db.session.rollback()
    except Exception:
        if job_id is not None:
            with F.app.app_context():
                db.session.rollback()
        raise
    finally:
        if job_id is not None:
            with _DISPATCH_POST_COMMIT_HOOKS_LOCK:
                _DISPATCH_POST_COMMIT_HOOKS_IN_PROGRESS.discard(job_id)



def retry_pending_dispatch_job_post_commit_hooks(limit: int = 500) -> int:
    """최종 상태 커밋 후 후처리 완료 표식이 없는 Job을 다시 처리한다."""
    with F.app.app_context():
        pending_job_rows = db.session.query(
            ModelFPDispatchJob.id,
            ModelFPDispatchJob.fp_item_id,
        ).filter(
            ModelFPDispatchJob.status.in_(('SUCCESS', 'FAILED')),
            ModelFPDispatchJob.completed_time.isnot(None),
            ModelFPDispatchJob.execution_stage.in_(
                DISPATCH_POST_COMMIT_PENDING_STAGES,
            ),
        ).order_by(
            ModelFPDispatchJob.id,
        ).limit(max(1, int(limit))).all()
        db.session.rollback()

    completed = 0
    for job_id, event_id in pending_job_rows:
        try:
            run_dispatch_job_post_commit_hooks(event_id, int(job_id))
            completed += 1
        except Exception:
            with F.app.app_context():
                db.session.rollback()
            P.logger.exception(
                'Dispatch Job post-commit recovery failed: job=%s event=%s',
                job_id, event_id,
            )
    return completed



def finish_dispatch_job(
    job: dict[str, Any],
    worker_id: str,
    error: Exception | str | None = None,
) -> None:
    """최신 Destination 실행 이력을 반영해 작업을 성공 또는 실패로 종료한다."""
    now = datetime.now()
    with F.app.app_context():
        job_record = db.session.query(ModelFPDispatchJob).filter(
            ModelFPDispatchJob.id == job['id'],
        ).first()
        if job_record is None:
            db.session.rollback()
            return

        event_id = job_record.fp_item_id
        if (
            job_record.status in ('SUCCESS', 'FAILED')
            and job_record.completed_time is not None
        ):
            # 상태 변경은 이전 호출에서 커밋됐지만 후처리가 실패한 경우,
            # terminal 상태를 유지한 채 알림·고아 정리만 다시 수행한다.
            hooks_pending = (
                job_record.execution_stage in DISPATCH_POST_COMMIT_PENDING_STAGES
            )
            db.session.rollback()
            if hooks_pending:
                run_dispatch_job_post_commit_hooks(event_id, int(job['id']))
            return

        if (
            job_record.status != 'RUNNING'
            or job_record.worker_id != worker_id
        ):
            db.session.rollback()
            return

        previous_execution_stage = (
            job_record.execution_stage if job_record is not None else None
        )
        raw_destination_ids = (
            job_record.destination_ids
            if job_record is not None
            else job.get('destination_ids') or []
        )
        expected_destination_ids = {
            int(destination_id)
            for destination_id in (raw_destination_ids or [])
            if (
                isinstance(destination_id, int)
                and not isinstance(destination_id, bool)
                and destination_id > 0
            )
        }

        destination_failures = []
        missing_destination_ids = []
        if error is None:
            latest_logs = {}
            log_rows = db.session.query(
                ModelFPDispatchLog.destination_id,
                ModelFPDispatchLog.destination_name,
                ModelFPDispatchLog.status,
            ).filter(
                ModelFPDispatchLog.job_id == job['id'],
            ).order_by(ModelFPDispatchLog.id).all()
            for row in log_rows:
                latest_logs[row.destination_id] = row

            destination_failures = [
                row for row in latest_logs.values()
                if row.status != 'SUCCESS'
            ]
            missing_destination_ids = sorted(
                expected_destination_ids - set(latest_logs)
            )

        destination_error_parts = []
        if destination_failures:
            failure_details = ', '.join(
                f"{row.destination_name or 'Destination'} (id={row.destination_id}, status={row.status or 'ERROR'})"
                for row in destination_failures
            )
            destination_error_parts.append(
                f'Destination 실행 실패: {failure_details}'
            )
        if missing_destination_ids:
            destination_error_parts.append(
                'Destination 실행 결과 누락: '
                + ', '.join(str(value) for value in missing_destination_ids)
            )
        destination_error = '; '.join(destination_error_parts) or None

        failed = (
            error is not None
            or bool(destination_failures)
            or bool(missing_destination_ids)
        )
        last_error = (
            format_dispatch_error('ERROR', error)[:4000]
            if error is not None
            else destination_error[:4000]
            if destination_error
            else None
        )
        values = {
            'updated_time': now,
            'worker_id': None,
            'lease_until': None,
            'last_error': last_error,
            'status': 'FAILED' if failed else 'SUCCESS',
            'completed_time': now,
            'execution_stage': (
                DISPATCH_POST_COMMIT_PENDING_FAILURE
                if failed else DISPATCH_POST_COMMIT_PENDING_SUCCESS
            ),
        }
        # 실제 실행 요청 단계에 진입하지 못한 실패는 특정 동작에 귀속하지 않는다.
        # 다음 동작을 준비하는 중 실패했다면 이전 동작 ID를 남기지 않는다.
        if not failed or previous_execution_stage != 'REQUESTING':
            values.update({
                'current_destination_id': None,
                'action_attempts': 0,
            })

        updated = db.session.query(ModelFPDispatchJob).filter(
            ModelFPDispatchJob.id == job['id'],
            ModelFPDispatchJob.status == 'RUNNING',
            ModelFPDispatchJob.worker_id == worker_id,
        ).update(values, synchronize_session=False)
        db.session.commit()

    if updated:
        run_dispatch_job_post_commit_hooks(event_id, int(job['id']))
    else:
        with F.app.app_context():
            terminal_row = db.session.query(
                ModelFPDispatchJob.status,
                ModelFPDispatchJob.completed_time,
                ModelFPDispatchJob.execution_stage,
                ModelFPDispatchJob.fp_item_id,
            ).filter(
                ModelFPDispatchJob.id == job['id'],
            ).first()
            db.session.rollback()
        if (
            terminal_row is not None
            and terminal_row.status in ('SUCCESS', 'FAILED')
            and terminal_row.completed_time is not None
            and terminal_row.execution_stage in DISPATCH_POST_COMMIT_PENDING_STAGES
        ):
            run_dispatch_job_post_commit_hooks(
                terminal_row.fp_item_id, int(job['id']),
            )



def finalize_dispatch_job_safely(
    job: dict[str, Any],
    worker_id: str,
    error: Exception | None = None,
) -> bool:
    """단일 Job 최종화를 제한 횟수로 재시도하고 배치의 나머지 작업을 보호한다."""
    job_id = int(job['id'])
    for attempt in range(3):
        try:
            with F.app.app_context():
                db.session.rollback()
            finish_dispatch_job(job, worker_id, error=error)
            return True
        except Exception:
            with F.app.app_context():
                db.session.rollback()
            if attempt == 2:
                P.logger.exception(
                    'Dispatch Job finalization failed permanently: job=%s',
                    job_id,
                )
                return False
            P.logger.warning(
                'Dispatch Job finalization failed; retrying: job=%s attempt=%s/3',
                job_id, attempt + 1, exc_info=True,
            )
            sleep(0.1 * (attempt + 1))
    return False



def defer_dispatch_job(
    job: dict[str, Any],
    worker_id: str,
    deferred: DispatchDeferred,
) -> None:
    """작업을 지연 상태로 돌리고 다음 실행 시각을 설정한다."""
    last_error = (
        None
        if deferred.stage == 'BUFFER_WAIT' or not deferred.reason
        else mask_sensitive_text(deferred.reason)[:4000]
    )

    for attempt in range(len(_DISPATCH_POST_COMMIT_RETRY_DELAYS) + 1):
        now = datetime.now()
        available_time = now + timedelta(seconds=deferred.wait_seconds)
        try:
            with F.app.app_context():
                updated = db.session.query(ModelFPDispatchJob).filter(
                    ModelFPDispatchJob.id == job['id'],
                    ModelFPDispatchJob.status == 'RUNNING',
                    ModelFPDispatchJob.worker_id == worker_id,
                ).update({
                    'status': 'PENDING',
                    'worker_id': None,
                    'lease_until': None,
                    'available_time': available_time,
                    'completed_time': None,
                    'updated_time': now,
                    'current_destination_id': deferred.destination_id,
                    'execution_stage': deferred.stage,
                    'action_attempts': deferred.action_attempts,
                    'last_error': last_error,
                }, synchronize_session=False)

                if updated:
                    event_id = db.session.query(
                        ModelFPDispatchJob.fp_item_id,
                    ).filter(
                        ModelFPDispatchJob.id == job['id'],
                    ).scalar()
                    db.session.commit()
                    already_deferred = True
                else:
                    db.session.rollback()
                    already_deferred, event_id = _get_matching_deferred_dispatch_event(
                        int(job['id']), deferred, last_error, now,
                    )

            if not already_deferred:
                P.logger.warning(
                    'Could not defer job=%s; worker lease is no longer owned',
                    job['id'],
                )
                return

            run_dispatch_job_post_commit_hooks(event_id)
            P.logger.debug(
                'Deferred job=%s destination=%s stage=%s retry=%s wait=%.1fs',
                job['id'], deferred.destination_id, deferred.stage,
                deferred.action_attempts, deferred.wait_seconds,
            )
            return
        except Exception:
            with F.app.app_context():
                db.session.rollback()
            if attempt >= len(_DISPATCH_POST_COMMIT_RETRY_DELAYS):
                raise
            P.logger.warning(
                'Dispatch defer transition follow-up failed; retrying: '
                'job=%s attempt=%s/3',
                job['id'], attempt + 1,
                exc_info=True,
            )
            sleep(_DISPATCH_POST_COMMIT_RETRY_DELAYS[attempt])



def _get_matching_deferred_dispatch_event(
    job_id: int,
    deferred: DispatchDeferred,
    last_error: str | None,
    now: datetime,
) -> tuple[bool, int | None]:
    """최근 커밋된 동일 보류 전이인지 확인해 후처리 재시도를 허용한다."""
    with F.app.app_context():
        row = db.session.query(
            ModelFPDispatchJob.status,
            ModelFPDispatchJob.worker_id,
            ModelFPDispatchJob.lease_until,
            ModelFPDispatchJob.available_time,
            ModelFPDispatchJob.completed_time,
            ModelFPDispatchJob.current_destination_id,
            ModelFPDispatchJob.execution_stage,
            ModelFPDispatchJob.action_attempts,
            ModelFPDispatchJob.last_error,
            ModelFPDispatchJob.updated_time,
            ModelFPDispatchJob.fp_item_id,
        ).filter(
            ModelFPDispatchJob.id == job_id,
        ).first()
        db.session.rollback()

    if row is None or row.updated_time is None or row.available_time is None:
        return False, None

    age_seconds = (now - row.updated_time).total_seconds()
    delay_seconds = abs(
        (row.available_time - row.updated_time).total_seconds()
        - deferred.wait_seconds
    )
    matches = (
        row.status == 'PENDING'
        and row.worker_id is None
        and row.lease_until is None
        and row.completed_time is None
        and row.current_destination_id == deferred.destination_id
        and row.execution_stage == deferred.stage
        and row.action_attempts == deferred.action_attempts
        and row.last_error == last_error
        and -2 <= age_seconds <= _DISPATCH_DEFER_REPLAY_WINDOW_SECONDS
        and delay_seconds <= _DISPATCH_DEFER_REPLAY_DELAY_TOLERANCE_SECONDS
    )
    return matches, row.fp_item_id if matches else None



def dispatch_jobs_heartbeat(
    job_ids: list[int],
    worker_id: str,
    stop_event: Event,
) -> None:
    """배치 작업 실행 중 소유 중인 lease를 단일 트랜잭션으로 주기 갱신한다."""
    normalized_job_ids = sorted({int(job_id) for job_id in job_ids})
    if not normalized_job_ids:
        return

    while not stop_event.wait(_DISPATCH_HEARTBEAT_INTERVAL):
        try:
            # 일부 작업은 이미 종료·보류됐을 수 있으므로 부분 갱신은 정상이다.
            # 갱신된 작업이 없으면 현재 소유 중인 RUNNING 작업도 없는 상태다.
            if not _renew_dispatch_job_leases(normalized_job_ids, worker_id):
                return
        except Exception as exc:
            P.logger.warning(
                'Lease renewal failed for job_ids=%s: %s',
                normalized_job_ids, exc,
            )
