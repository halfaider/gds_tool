"""DB 기반 Destination 작업 큐의 등록, 선점 및 상태 전이."""

from contextlib import nullcontext
from datetime import datetime, timedelta
from threading import Event
from typing import Any

from flask import has_app_context
from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError

from ..persistence.models import (
    ModelFPDestination,
    ModelFPDispatchGroup,
    ModelFPDispatchJob,
    ModelFPDispatchLog,
    ModelFPServerProfile,
)
from ..persistence.transaction import begin_write_transaction
from ...model import ModelFPItem
from ...setup import F, P, db
from ..transport.http import (
    format_dispatch_error,
    mask_sensitive_text,
    mask_sensitive_url,
)
from ..config.presets import get_destination_presets
from ..config.profile import resolve_destination_config
from .events import notify_dispatch_log_updated
from ..persistence.logs import save_dispatch_log_in_transaction
from ..destinations.registry import get_dispatcher
from ..domain.paths import get_folder_buffer_key
from ..domain.queue import DispatchQueuePolicy
from ..domain.plan import snapshot_destination_orders
from ..domain.status import (
    DEDICATED_QUEUE_STAGES,
    DISCORD_QUEUE_RUNNING_STAGE,
    RATE_LIMIT_EXECUTION_STAGE,
)
from ..policies.rate_limit import RETRYABLE_STATUS_CODES, RETRYABLE_STATUSES
from .buffer import (
    create_buffer_stage_state,
    get_active_buffer_settings,
    get_buffer_deadline,
    get_buffer_settings,
    get_next_buffer_deadline,
    normalize_buffer_stage_state,
)


_DISPATCH_LEASE_SECONDS = 300
_DISPATCH_MAX_WORKER_RECOVERIES = 5
_DISPATCH_HEARTBEAT_INTERVAL = 30
_DISPATCH_MAX_BATCH_SIZE = 50


def _serialize_fp_item_event_data(
    item: ModelFPItem,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """fp_item 원본 행을 Dispatch 실행용 이벤트 데이터로 변환한다."""
    item_data = (
        item.as_dict()
        if hasattr(item, 'as_dict')
        else {
            column.name: getattr(item, column.name)
            for column in ModelFPItem.__table__.columns
        }
    )
    raw_data = item.data if isinstance(item.data, dict) else {}
    return item_data, raw_data


def _get_dispatch_job_event_data(
    job: ModelFPDispatchJob,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """작업에 저장된 수동 이벤트 스냅샷 또는 연결된 fp_item 원본을 반환한다."""
    if job.fp_item_id is None:
        item_data = job.item_data if isinstance(job.item_data, dict) else {}
        raw_data = job.raw_data if isinstance(job.raw_data, dict) else {}
        return item_data, raw_data

    item = db.session.query(ModelFPItem).filter(
        ModelFPItem.id == job.fp_item_id
    ).first()
    if item is None:
        return None
    return _serialize_fp_item_event_data(item)


def _get_dispatch_job_event_data_map(
    jobs: list[ModelFPDispatchJob],
) -> dict[int, tuple[dict[str, Any], dict[str, Any]]]:
    """작업 후보의 fp_item 원본을 한 번에 조회해 작업 ID별로 매핑한다."""
    fp_item_ids = {
        int(job.fp_item_id)
        for job in jobs
        if job.fp_item_id is not None
    }
    items_by_id: dict[int, ModelFPItem] = {}
    if fp_item_ids:
        items_by_id = {
            int(item.id): item
            for item in db.session.query(ModelFPItem).filter(
                ModelFPItem.id.in_(fp_item_ids)
            ).all()
        }

    event_data_by_job_id: dict[
        int, tuple[dict[str, Any], dict[str, Any]],
    ] = {}
    for job in jobs:
        if job.fp_item_id is None:
            item_data = job.item_data if isinstance(job.item_data, dict) else {}
            raw_data = job.raw_data if isinstance(job.raw_data, dict) else {}
            event_data_by_job_id[int(job.id)] = item_data, raw_data
            continue

        item = items_by_id.get(int(job.fp_item_id))
        if item is not None:
            event_data_by_job_id[int(job.id)] = (
                _serialize_fp_item_event_data(item)
            )
    return event_data_by_job_id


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


def set_dispatch_job_progress(
    job_id: int | None,
    worker_id: str | None,
    destination_id: int | None,
    stage: str,
) -> None:
    """현재 작업이 소유한 실행 동작과 내부 실행 상태를 갱신한다."""
    if job_id is None or worker_id is None:
        return
    with F.app.app_context():
        job = db.session.query(ModelFPDispatchJob).filter(
            ModelFPDispatchJob.id == job_id,
            ModelFPDispatchJob.status == 'RUNNING',
            ModelFPDispatchJob.worker_id == worker_id,
        ).first()
        if job is None:
            db.session.rollback()
            raise RuntimeError(
                f'Destination 작업 소유권을 잃어 내부 실행 상태를 갱신할 수 없습니다. job_id={job_id}'
            )
        if job.current_destination_id != destination_id:
            job.action_attempts = 0
        job.current_destination_id = destination_id
        job.execution_stage = stage
        job.updated_time = datetime.now()
        fp_item_id = job.fp_item_id
        db.session.commit()
    notify_dispatch_log_updated(fp_item_id)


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


def record_dispatch_failure(
    item_dict: dict[str, Any],
    raw_data: dict[str, Any],
    destination_dict: dict[str, Any],
    error_message: str,
) -> None:
    """그룹 접수 실패 이력을 원본 이벤트 삭제와 원자적으로 저장한다."""
    item_dict = item_dict or {}
    event_id = item_dict.get('id')
    raw_snapshot = raw_data if isinstance(raw_data, dict) else item_dict.get('data', {})
    try:
        with F.app.app_context():
            profile = ModelFPServerProfile.get_by_id(
                int(destination_dict.get('profile_id') or 0),
            )
            if profile is not None:
                destination_dict = resolve_destination_config(
                    destination_dict, profile.as_dict(),
                )
        dispatcher = get_dispatcher(destination_dict, get_destination_presets())
        request_fields = dispatcher.get_failure_log_fields(destination_dict)
    except Exception:
        connection = (destination_dict.get('server_config') or {}).get('connection') or {}
        request_fields = {
            'request_method': (destination_dict.get('method') or 'POST').upper(),
            'request_url': mask_sensitive_url(
                connection.get('url') or destination_dict.get('url_template') or ''
            ),
        }

    log_data = {
        'fp_item_id': event_id,
        'gds_path': item_dict.get('gds_path'),
        'scan_mode': item_dict.get('scan_mode'),
        'context_data': {
            'item': item_dict,
            'raw': raw_snapshot if isinstance(raw_snapshot, dict) else {},
        },
        'destination_id': destination_dict.get('id'),
        'destination_name': destination_dict.get('name') or '',
        'status': 'ERROR',
        'status_code': None,
        'request_method': request_fields['request_method'],
        'request_url': request_fields['request_url'],
        'request_headers': None,
        'request_body': None,
        'response_data': None,
        'error_message': format_dispatch_error('ERROR', error_message),
        'elapsed_ms': 0,
    }

    try:
        with F.app.app_context():
            begin_write_transaction(db.session, ModelFPItem)
            if event_id is not None and db.session.query(ModelFPItem.id).filter(
                ModelFPItem.id == event_id
            ).first() is None:
                db.session.rollback()
                P.logger.warning(
                    'Skip dispatch failure log for deleted fp_item_id=%s',
                    event_id,
                )
                return
            save_dispatch_log_in_transaction(log_data)
            db.session.commit()
        notify_dispatch_log_updated(event_id)
    except Exception:
        with F.app.app_context():
            db.session.rollback()
        P.logger.exception(
            'Failed to save dispatch failure log for destination_id=%s',
            destination_dict.get('id'),
        )


def enqueue_dispatch_group(
    group_id: int,
    fp_item_id: int | None,
    item_dict: dict[str, Any],
    raw_data: dict[str, Any],
    failure_steps: list[dict[str, Any]],
    dedupe_key: str,
    start_destination_id: int | None = None,
    force: bool = False,
    record_failure_logs: bool = True,
    commit_transaction: bool = True,
    raise_errors: bool = False,
) -> bool:
    """실행 작업을 DB에 등록한다. 외부 트랜잭션 참여와 오류 전파를 지원한다."""
    raw_snapshot = raw_data if isinstance(raw_data, dict) else item_dict.get('data', {})
    try:
        context = nullcontext() if has_app_context() else F.app.app_context()
        with context:
            begin_write_transaction(db.session, ModelFPItem)
            if fp_item_id is not None and db.session.query(ModelFPItem.id).filter(
                ModelFPItem.id == fp_item_id
            ).with_for_update().first() is None:
                raise RuntimeError(
                    f'원본 GDS 변경 이벤트가 삭제되었습니다. fp_item_id={fp_item_id}'
                )

            existing = db.session.query(ModelFPDispatchJob.id).filter(
                ModelFPDispatchJob.dedupe_key == dedupe_key
            ).first()
            if existing:
                if commit_transaction:
                    db.session.commit()
                return True

            group = db.session.query(ModelFPDispatchGroup).filter(
                ModelFPDispatchGroup.id == int(group_id)
            ).first()
            if group is None:
                raise RuntimeError(
                    f'Destination 그룹을 찾을 수 없습니다. group_id={group_id}'
                )

            snapshot_ids = [
                int(step['id'])
                for step in (failure_steps or [])
                if step.get('id') is not None
            ]
            existing_destination_ids = {
                row[0]
                for row in db.session.query(ModelFPDestination.id).filter(
                    ModelFPDestination.id.in_(snapshot_ids)
                ).all()
            } if snapshot_ids else set()
            missing_destination_ids = [
                destination_id for destination_id in snapshot_ids
                if destination_id not in existing_destination_ids
            ]
            if missing_destination_ids:
                raise RuntimeError(
                    '접수하려는 실행 동작이 삭제되었습니다. '
                    f'destination_ids={missing_destination_ids}'
                )

            now = datetime.now()
            destination_orders = snapshot_destination_orders(failure_steps)
            first_order = min(destination_orders.values(), default=None)
            first_stage_steps = [
                step for step in failure_steps
                if destination_orders.get(str(step.get('id'))) == first_order
            ]
            first_stage_settings = [
                get_buffer_settings(step) for step in first_stage_steps
            ]
            active_first_stage_settings = [
                item for item in first_stage_settings if item['interval'] > 0
            ]
            has_debounce = any(
                item['strategy'] == 'debounce'
                for item in active_first_stage_settings
            )
            folder_key = get_folder_buffer_key(item_dict)
            buffer_state = {}
            available_time = now
            pending_batch_jobs = []
            if active_first_stage_settings and folder_key and not force:
                pending_rows = db.session.query(ModelFPDispatchJob).filter(
                    ModelFPDispatchJob.group_id == int(group_id),
                    ModelFPDispatchJob.status == 'PENDING',
                    ModelFPDispatchJob.current_destination_id.is_(None),
                    ModelFPDispatchJob.start_destination_id.is_(None),
                    ModelFPDispatchJob.execution_stage.is_(None),
                    ModelFPDispatchJob.force.is_(False),
                ).order_by(ModelFPDispatchJob.created_time).all()
                matching_destination_rows = [
                    row for row in pending_rows
                    if (
                        list(row.destination_ids or []) == snapshot_ids
                        and (row.destination_orders or {}) == destination_orders
                    )
                ]
                event_data_by_job_id = _get_dispatch_job_event_data_map(
                    matching_destination_rows,
                )
                pending_batch_jobs = [
                    row for row in matching_destination_rows
                    if (
                        (event_data := event_data_by_job_id.get(int(row.id))) is not None
                        and get_folder_buffer_key(event_data[0]) == folder_key
                    )
                ]

                batch_window_expired = any(
                    get_next_buffer_deadline(
                        active_first_stage_settings,
                        normalize_buffer_stage_state(
                            (row.buffer_state or {}).get(str(first_order)),
                            row.created_time or now,
                        ),
                        now,
                    ) <= now
                    for row in pending_batch_jobs
                )
                if batch_window_expired:
                    for pending_job in pending_batch_jobs:
                        pending_job.available_time = now
                    pending_batch_jobs = []

                prior_states = [
                    normalize_buffer_stage_state(
                        (row.buffer_state or {}).get(str(first_order)),
                        row.created_time or now,
                    )
                    for row in pending_batch_jobs
                    if (row.buffer_state or {}).get(str(first_order))
                ]
                batch_started = min(
                    [
                        datetime.fromisoformat(state['batch_started'])
                        for state in prior_states
                    ]
                    + [
                        row.created_time for row in pending_batch_jobs
                        if row.created_time
                    ]
                    + [now]
                )
                debounce_updated = (
                    now
                    if has_debounce
                    else max(
                        [
                            datetime.fromisoformat(state['debounce_updated'])
                            for state in prior_states
                        ] + [batch_started]
                    )
                )
                stage_state = create_buffer_stage_state(
                    batch_started, debounce_updated,
                )
                available_time = (
                    now
                    if len(active_first_stage_settings) < len(first_stage_steps)
                    else get_next_buffer_deadline(
                        active_first_stage_settings, stage_state, now,
                    )
                )
                buffer_state[str(first_order)] = stage_state

                for pending_job in pending_batch_jobs:
                    existing_state = dict(pending_job.buffer_state or {})
                    existing_state[str(first_order)] = stage_state
                    pending_job.buffer_state = existing_state
                    pending_job.available_time = available_time
                    if has_debounce:
                        pending_job.updated_time = now

            if folder_key and not force:
                waiting_rows = db.session.query(ModelFPDispatchJob).filter(
                    ModelFPDispatchJob.group_id == int(group_id),
                    ModelFPDispatchJob.status == 'PENDING',
                    ModelFPDispatchJob.current_destination_id.isnot(None),
                    ModelFPDispatchJob.start_destination_id.is_(None),
                    ModelFPDispatchJob.execution_stage == 'BUFFER_WAIT',
                    ModelFPDispatchJob.force.is_(False),
                ).order_by(ModelFPDispatchJob.created_time).all()
                matching_waiting_rows = [
                    row for row in waiting_rows
                    if (
                        list(row.destination_ids or []) == snapshot_ids
                        and (row.destination_orders or {}) == destination_orders
                    )
                ]
                waiting_event_data = _get_dispatch_job_event_data_map(
                    matching_waiting_rows,
                )
                steps_by_id = {
                    int(step['id']): step for step in failure_steps
                }
                for waiting_job in matching_waiting_rows:
                    event_data = waiting_event_data.get(int(waiting_job.id))
                    if (
                        event_data is None
                        or get_folder_buffer_key(event_data[0]) != folder_key
                    ):
                        continue
                    waiting_destination_id = int(
                        waiting_job.current_destination_id
                    )
                    waiting_order = (waiting_job.destination_orders or {}).get(
                        str(waiting_destination_id),
                    )
                    if waiting_order is None:
                        continue
                    sibling_steps = [
                        step for step in failure_steps
                        if destination_orders.get(str(step['id'])) == int(waiting_order)
                    ]
                    sibling_settings = [
                        get_buffer_settings(step) for step in sibling_steps
                    ]
                    if not any(
                        item['strategy'] == 'debounce' and item['interval'] > 0
                        for item in sibling_settings
                    ):
                        continue

                    state_key = str(int(waiting_order))
                    stage_state = normalize_buffer_stage_state(
                        (waiting_job.buffer_state or {}).get(state_key),
                        waiting_job.updated_time or waiting_job.created_time or now,
                    )
                    stage_state['debounce_updated'] = now.isoformat()
                    updated_state = dict(waiting_job.buffer_state or {})
                    updated_state[state_key] = stage_state
                    waiting_job.buffer_state = updated_state
                    waiting_step = steps_by_id.get(waiting_destination_id)
                    if waiting_step is not None:
                        waiting_settings = get_buffer_settings(waiting_step)
                        if (
                            waiting_settings['strategy'] == 'debounce'
                            and waiting_settings['interval'] > 0
                        ):
                            waiting_job.available_time = get_buffer_deadline(
                                waiting_settings, stage_state, now,
                            )
                    waiting_job.updated_time = now

            job = ModelFPDispatchJob()
            job.dedupe_key = dedupe_key
            job.group_id = int(group_id)
            job.fp_item_id = fp_item_id
            # fp_item이 있는 일반 이벤트는 원본 행에서 실행 시 다시 읽는다.
            # fp_item이 없는 수동 주입만 재실행 가능한 스냅샷을 보존한다.
            job.item_data = item_dict if fp_item_id is None else {}
            job.raw_data = (
                raw_snapshot if isinstance(raw_snapshot, dict) else {}
            ) if fp_item_id is None else {}
            job.destination_ids = snapshot_ids
            job.destination_orders = destination_orders
            job.buffer_state = buffer_state
            job.start_destination_id = start_destination_id
            job.force = bool(force)
            job.available_time = available_time
            db.session.add(job)
            if commit_transaction:
                db.session.commit()
        if commit_transaction:
            try:
                notify_dispatch_log_updated(fp_item_id)
            except Exception:
                P.logger.exception(
                    'Dispatch 대기열 등록 후 이력 알림 실패: fp_item_id=%s',
                    fp_item_id,
                )
        return True
    except IntegrityError:
        if raise_errors:
            raise
        rollback_context = (
            nullcontext() if has_app_context() else F.app.app_context()
        )
        with rollback_context:
            db.session.rollback()
            existing = db.session.query(ModelFPDispatchJob.id).filter(
                ModelFPDispatchJob.dedupe_key == dedupe_key
            ).first()
            if existing:
                return True
    except Exception as exc:
        if raise_errors:
            raise
        rollback_context = (
            nullcontext() if has_app_context() else F.app.app_context()
        )
        with rollback_context:
            db.session.rollback()
        error_message = f'DB 작업 대기열 등록 실패: {mask_sensitive_url(str(exc))}'
        if record_failure_logs:
            for step in failure_steps:
                record_dispatch_failure(item_dict, raw_snapshot, step, error_message)
            P.logger.exception(error_message)
        else:
            P.logger.debug(
                'Dispatch 재접수 실패 (기존 실패 이력 유지): %s', error_message,
            )
        return False

    error_message = 'DB 작업 대기열의 중복 키를 확인하지 못했습니다.'
    if record_failure_logs:
        for step in failure_steps:
            record_dispatch_failure(item_dict, raw_snapshot, step, error_message)
        P.logger.error(error_message)
    else:
        P.logger.debug(
            'Dispatch 재접수 실패 (기존 실패 이력 유지): %s', error_message,
        )
    return False


def _claim_dispatch_job_row(
    job: ModelFPDispatchJob,
    worker_id: str,
    queue_policy: DispatchQueuePolicy | None,
    now: datetime,
    pending_stage: Any,
    running_stage: Any,
    event_data: tuple[dict[str, Any], dict[str, Any]] | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """작업을 선점하고 lease 만료에 따른 워커 복구 횟수를 제한한다."""
    if event_data is None:
        event_data = _get_dispatch_job_event_data(job)
    if event_data is None:
        return None, False
    item_data, raw_data = event_data

    recovering = job.status == 'RUNNING'
    recovery_count = int(job.attempt_count or 0) + (1 if recovering else 0)
    conditions = [ModelFPDispatchJob.id == job.id]
    if recovering:
        conditions.extend((
            ModelFPDispatchJob.status == 'RUNNING',
            ModelFPDispatchJob.lease_until <= now,
            ModelFPDispatchJob.worker_id == job.worker_id,
            running_stage,
        ))
    else:
        conditions.extend((
            ModelFPDispatchJob.status == 'PENDING',
            ModelFPDispatchJob.available_time <= now,
            pending_stage,
        ))

    if job.execution_stage is None:
        conditions.append(ModelFPDispatchJob.execution_stage.is_(None))
    else:
        conditions.append(ModelFPDispatchJob.execution_stage == job.execution_stage)

    if recovering and recovery_count > _DISPATCH_MAX_WORKER_RECOVERIES:
        updated = db.session.query(ModelFPDispatchJob).filter(*conditions).update({
            'status': 'FAILED',
            'worker_id': None,
            'lease_until': None,
            'completed_time': now,
            'updated_time': now,
            'last_error': (
                '워커 비정상 종료로 최대 복구 시도 횟수를 초과했습니다.'
            ),
            'execution_stage': 'FAILED',
            'attempt_count': recovery_count,
            'current_destination_id': (
                job.current_destination_id
                if job.execution_stage in (
                    'REQUESTING', DISCORD_QUEUE_RUNNING_STAGE,
                ) else None
            ),
            'action_attempts': (
                job.action_attempts
                if job.execution_stage in (
                    'REQUESTING', DISCORD_QUEUE_RUNNING_STAGE,
                ) else 0
            ),
        }, synchronize_session=False)
        if updated:
            P.logger.error(
                'Job permanently failed after worker loss: job_id=%s', job.id,
            )
        return None, bool(updated)

    execution_stage = (
        queue_policy.running_stage
        if queue_policy is not None
        else RATE_LIMIT_EXECUTION_STAGE
        if job.current_destination_id is not None
        else job.execution_stage
    )
    updated = db.session.query(ModelFPDispatchJob).filter(*conditions).update({
        'status': 'RUNNING',
        'worker_id': worker_id,
        'lease_until': now + timedelta(seconds=_DISPATCH_LEASE_SECONDS),
        'started_time': now,
        'updated_time': now,
        'attempt_count': recovery_count,
        'execution_stage': execution_stage,
        'last_error': None,
    }, synchronize_session=False)
    if updated != 1:
        return None, False

    return {
        'id': job.id,
        'group_id': job.group_id,
        'fp_item_id': job.fp_item_id,
        'item_data': item_data,
        'raw_data': raw_data,
        'destination_ids': job.destination_ids or [],
        'destination_orders': job.destination_orders or {},
        'buffer_state': job.buffer_state or {},
        'created_time': job.created_time,
        'start_destination_id': job.start_destination_id,
        'current_destination_id': job.current_destination_id,
        'execution_stage': execution_stage,
        'action_attempts': int(job.action_attempts or 0),
        'force': bool(job.force),
        'attempt_count': recovery_count,
    }, True


def _get_batch_retry_signatures(
    jobs: list[ModelFPDispatchJob],
) -> dict[int, tuple[int, ...]]:
    """각 작업의 Destination별 누적 일시 오류 횟수를 배치 호환 기준으로 반환한다."""
    destination_ids = sorted({
        int(destination_id)
        for job in jobs
        for destination_id in (job.destination_ids or [])
    })
    job_ids = [int(job.id) for job in jobs]
    retry_counts: dict[int, dict[int, int]] = {
        job_id: {} for job_id in job_ids
    }

    if destination_ids:
        rows = db.session.query(
            ModelFPDispatchLog.job_id,
            ModelFPDispatchLog.destination_id,
            func.count(ModelFPDispatchLog.id),
        ).filter(
            ModelFPDispatchLog.job_id.in_(job_ids),
            ModelFPDispatchLog.destination_id.in_(destination_ids),
            or_(
                ModelFPDispatchLog.status_code.in_(RETRYABLE_STATUS_CODES),
                ModelFPDispatchLog.status.in_(RETRYABLE_STATUSES),
            ),
        ).group_by(
            ModelFPDispatchLog.job_id,
            ModelFPDispatchLog.destination_id,
        ).all()
        for job_id, destination_id, count in rows:
            retry_counts[int(job_id)][int(destination_id)] = int(count)

    signatures = {}
    for job in jobs:
        job_id = int(job.id)
        current_destination_id = job.current_destination_id
        signatures[job_id] = tuple(
            max(
                int(job.action_attempts or 0)
                if current_destination_id == destination_id else 0,
                retry_counts[job_id].get(destination_id, 0),
            )
            for destination_id in destination_ids
        )
    return signatures


def claim_dispatch_job(
    worker_id: str,
    queue_policy: DispatchQueuePolicy | None = None,
) -> dict[str, Any] | None:
    """공용 DB 큐에서 내부 실행 상태에 맞는 작업 하나를 원자적으로 선점한다."""
    now = datetime.now()
    stage = ModelFPDispatchJob.execution_stage
    if queue_policy is not None:
        pending_stage = stage == queue_policy.pending_stage
        running_stage = stage == queue_policy.running_stage
    else:
        pending_stage = or_(
            stage.is_(None),
            stage.notin_(DEDICATED_QUEUE_STAGES),
        )
        running_stage = or_(
            stage.is_(None),
            stage.notin_(DEDICATED_QUEUE_STAGES),
        )

    with F.app.app_context():
        begin_write_transaction(db.session, ModelFPDispatchJob)
        event_exists = db.session.query(ModelFPItem.id).filter(
            ModelFPItem.id == ModelFPDispatchJob.fp_item_id
        ).exists()
        eligible = and_(
            or_(
                and_(
                    ModelFPDispatchJob.status == 'PENDING',
                    ModelFPDispatchJob.available_time <= now,
                    pending_stage,
                ),
                and_(
                    ModelFPDispatchJob.status == 'RUNNING',
                    ModelFPDispatchJob.lease_until.isnot(None),
                    ModelFPDispatchJob.lease_until <= now,
                    running_stage,
                ),
            ),
            or_(
                ModelFPDispatchJob.fp_item_id.is_(None),
                event_exists,
            ),
        )
        job = (
            db.session.query(ModelFPDispatchJob)
            .filter(eligible)
            .order_by(ModelFPDispatchJob.id)
            .first()
        )
        if job is None:
            db.session.rollback()
            return None

        # eligible excludes known orphan jobs. Recheck only protects against
        # an event deleted between candidate selection and this lookup; periodic
        # orphan cleanup is handled by the reconcile loop.
        if job.fp_item_id is not None and db.session.query(ModelFPItem.id).filter(
            ModelFPItem.id == job.fp_item_id
        ).with_for_update().first() is None:
            event_id = job.fp_item_id
            db.session.rollback()
            cleaned = ModelFPItem.cleanup_dispatch_history_for_missing_event(event_id)
            P.logger.warning(
                '%s for deleted fp_item_id=%s',
                'Discarded orphaned destination history'
                if cleaned else 'Deferred orphaned destination cleanup until active jobs finish',
                event_id,
            )
            return None

        job_event_data = _get_dispatch_job_event_data(job)
        if job_event_data is None:
            db.session.rollback()
            return None
        job_item_data, _job_raw_data = job_event_data

        is_lease_recovery = job.status == 'RUNNING'
        destination_dicts = []
        if not job.force and job.destination_ids:
            destination_dicts = [
                row.as_dict()
                for row in db.session.query(ModelFPDestination).filter(
                    ModelFPDestination.id.in_(job.destination_ids)
                ).all()
            ]
        destination_by_id = {
            int(item['id']): item for item in destination_dicts
        }
        active_buffer_settings = get_active_buffer_settings(destination_dicts)
        folder_key = get_folder_buffer_key(job_item_data)
        buffered = bool(active_buffer_settings and folder_key)

        collect_batch = False
        if not job.force and folder_key:
            if queue_policy is not None or job.current_destination_id is not None:
                current_step = destination_by_id.get(
                    int(job.current_destination_id or 0),
                )
                collect_batch = bool(
                    current_step
                    and get_buffer_settings(current_step)['interval'] > 0
                )
                if queue_policy is not None:
                    buffered = collect_batch
            elif job.execution_stage is None and job.start_destination_id is None:
                order_snapshot = job.destination_orders or {}
                first_order = min(
                    (int(value) for value in order_snapshot.values()),
                    default=None,
                )
                collect_batch = any(
                    order_snapshot.get(str(item['id'])) is not None
                    and int(order_snapshot[str(item['id'])]) == first_order
                    and get_buffer_settings(item)['interval'] > 0
                    for item in destination_dicts
                )
            else:
                collect_batch = buffered

        selected_jobs = [job]
        if collect_batch:
            if is_lease_recovery:
                candidate_query = db.session.query(ModelFPDispatchJob).filter(
                    ModelFPDispatchJob.group_id == job.group_id,
                    ModelFPDispatchJob.status == 'RUNNING',
                    ModelFPDispatchJob.worker_id == job.worker_id,
                    ModelFPDispatchJob.lease_until <= now,
                    ModelFPDispatchJob.current_destination_id
                    == job.current_destination_id,
                    ModelFPDispatchJob.start_destination_id
                    == job.start_destination_id,
                    ModelFPDispatchJob.force == job.force,
                    running_stage,
                )
            else:
                candidate_query = db.session.query(ModelFPDispatchJob).filter(
                    ModelFPDispatchJob.group_id == job.group_id,
                    ModelFPDispatchJob.status == 'PENDING',
                    ModelFPDispatchJob.available_time <= now,
                    ModelFPDispatchJob.current_destination_id
                    == job.current_destination_id,
                    ModelFPDispatchJob.start_destination_id
                    == job.start_destination_id,
                    ModelFPDispatchJob.force == job.force,
                    pending_stage,
                )
            if job.execution_stage is None:
                candidate_query = candidate_query.filter(
                    ModelFPDispatchJob.execution_stage.is_(None)
                )
            else:
                candidate_query = candidate_query.filter(
                    ModelFPDispatchJob.execution_stage == job.execution_stage
                )
            candidate_rows = [
                candidate
                for candidate in candidate_query.order_by(ModelFPDispatchJob.id).all()
                if (
                    candidate.id != job.id
                    and list(candidate.destination_ids or [])
                    == list(job.destination_ids or [])
                    and (candidate.destination_orders or {})
                    == (job.destination_orders or {})
                )
            ]
            candidate_event_data_by_job_id = _get_dispatch_job_event_data_map(
                candidate_rows,
            )
            folder_candidates = [
                candidate
                for candidate in candidate_rows
                if (
                    (event_data := candidate_event_data_by_job_id.get(
                        int(candidate.id),
                    )) is not None
                    and get_folder_buffer_key(event_data[0]) == folder_key
                )
            ]
            retry_signatures = _get_batch_retry_signatures([
                job, *folder_candidates,
            ])
            first_retry_signature = retry_signatures[int(job.id)]
            compatible_candidates = [
                candidate for candidate in folder_candidates
                if retry_signatures[int(candidate.id)] == first_retry_signature
            ]
            max_batch_size = (
                _DISPATCH_MAX_BATCH_SIZE
                if queue_policy is None
                else queue_policy.max_batch_size
            )
            for candidate in compatible_candidates:
                if (
                    max_batch_size is not None
                    and len(selected_jobs) >= max_batch_size
                ):
                    break
                candidate_event_data = candidate_event_data_by_job_id[
                    int(candidate.id)
                ]
                selected_jobs.append((candidate, candidate_event_data))

        first_job_data, first_changed = _claim_dispatch_job_row(
            job, worker_id, queue_policy, now, pending_stage, running_stage,
            event_data=job_event_data,
        )
        if not first_changed:
            db.session.rollback()
            return None
        if first_job_data is None:
            db.session.commit()
            notify_dispatch_log_updated(job.fp_item_id)
            return None

        job_data_list = [first_job_data]
        recovery_failed_event_ids = []
        for candidate, candidate_event_data in selected_jobs[1:]:
            candidate_data, candidate_changed = _claim_dispatch_job_row(
                candidate,
                worker_id,
                queue_policy,
                now,
                pending_stage,
                running_stage,
                event_data=candidate_event_data,
            )
            if candidate_data is not None:
                job_data_list.append(candidate_data)
            elif candidate_changed:
                recovery_failed_event_ids.append(candidate.fp_item_id)

        db.session.commit()
        notify_dispatch_log_updated([
            *(
                job_data.get('fp_item_id')
                for job_data in job_data_list
            ),
            *recovery_failed_event_ids,
        ])
        job_data = dict(job_data_list[0])
        job_data['batch_jobs'] = job_data_list
        job_data['buffered'] = buffered
        job_data['collect_batch'] = collect_batch
        return job_data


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
                'lease_until': now + timedelta(seconds=_DISPATCH_LEASE_SECONDS),
                'updated_time': now,
            }, synchronize_session=False)
            db.session.commit()
            return updated
        except Exception:
            db.session.rollback()
            raise


def _renew_dispatch_job_lease(job_id: int, worker_id: str) -> bool:
    """작업 소유권을 확인하고 단일 작업의 lease 만료 시각을 연장한다."""
    return _renew_dispatch_job_leases([job_id], worker_id) == 1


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
                '%s (id=%s, status=%s)' % (
                    row.destination_name or 'Destination',
                    row.destination_id,
                    row.status or 'ERROR',
                )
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
            'execution_stage': 'FAILED' if failed else 'COMPLETED',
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
        notify_dispatch_log_updated(job.get('fp_item_id'))
    if updated and job.get('fp_item_id') is not None:
        ModelFPItem.cleanup_dispatch_history_for_missing_event(
            job['fp_item_id'],
        )


def defer_dispatch_job(
    job: dict[str, Any],
    worker_id: str,
    deferred: DispatchDeferred,
) -> None:
    """작업을 지연 상태로 돌리고 다음 실행 시각을 설정한다."""
    now = datetime.now()
    available_time = now + timedelta(seconds=deferred.wait_seconds)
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
            'last_error': (
                None
                if deferred.stage == 'BUFFER_WAIT' or not deferred.reason
                else mask_sensitive_text(deferred.reason)[:4000]
            ),
        }, synchronize_session=False)
        db.session.commit()

    if updated:
        notify_dispatch_log_updated(job.get('fp_item_id'))
    if updated and job.get('fp_item_id') is not None:
        ModelFPItem.cleanup_dispatch_history_for_missing_event(
            job['fp_item_id'],
        )

    if updated:
        P.logger.debug(
            'Deferred job=%s destination=%s stage=%s retry=%s wait=%.1fs',
            job['id'], deferred.destination_id, deferred.stage,
            deferred.action_attempts, deferred.wait_seconds,
        )
    else:
        P.logger.warning(
            'Could not defer job=%s; worker lease is no longer owned',
            job['id'],
        )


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
