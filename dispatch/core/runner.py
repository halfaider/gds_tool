"""Destination 실행과 공통 실행 이력 저장."""

from typing import Any

from ...model import ModelFPItem
from ..persistence.models import ModelFPDestination, ModelFPServerProfile
from ...setup import F, P
from ..transport.http import format_dispatch_error
from ..destinations.registry import get_dispatcher
from .settings import get_default_timeout, get_dispatch_max_retries
from ..config.presets import get_destination_presets
from ..persistence.logs import save_dispatch_log
from .events import notify_dispatch_log_updated
from .queue import DispatchDeferred, set_dispatch_job_progress
from ..policies.rate_limit import get_retry_decision
from ..domain.paths import get_folder_buffer_key
from ..domain.metadata import normalize_event_item
from ..config.profile import resolve_destination_config


def _build_dispatch_execution_failure_log(
    dispatcher: Any,
    destination_config: dict[str, Any],
    error: Exception,
    fp_item_id: int | None = None,
    item_data: dict[str, Any] | None = None,
    raw_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """요청 실행 중 예외가 발생한 동작의 실패 로그를 구성한다."""
    try:
        failure_fields = dispatcher.get_failure_log_fields(destination_config)
    except Exception:
        failure_fields = {}

    item_snapshot = dict(item_data or {})
    try:
        local_path = dispatcher.get_event_local_path(
            destination_config, item_snapshot,
        )
    except Exception:
        local_path = None

    return {
        'fp_item_id': fp_item_id,
        'gds_path': item_snapshot.get('gds_path'),
        'local_path': local_path,
        'scan_mode': item_snapshot.get('scan_mode'),
        'context_data': {
            'item': item_snapshot,
            'raw': raw_data if isinstance(raw_data, dict) else {},
        },
        'destination_id': destination_config.get('id'),
        'destination_name': destination_config.get('name') or '',
        **failure_fields,
        'status': 'ERROR',
        'status_code': None,
        'request_headers': '{}',
        'request_body': '',
        'response_data': '',
        'error_message': format_dispatch_error('ERROR', error),
        'elapsed_ms': 0,
    }


def run_single_dispatch(
    fp_item_id: int | None, destination_id: int,
    item_override: dict[str, Any] | None = None,
    raw_override: dict[str, Any] | None = None,
    save_log: bool = True, retry_count: int = 0,
    apply_rate_limit: bool = True, apply_retries: bool = True,
    job_id: int | None = None, worker_id: str | None = None,
    worker_dispatch: bool = False,
) -> dict[str, Any]:
    """Destination 실행기를 선택해 실행 동작 하나를 수행하고 공통 이력을 저장한다."""
    with F.app.app_context():
        destination = ModelFPDestination.get_by_id(int(destination_id))
        if destination is None:
            raise RuntimeError(
                f'실행 동작을 찾을 수 없습니다. destination_id={destination_id}'
            )
        profile = getattr(destination, 'profile', None)
        if profile is None:
            profile = ModelFPServerProfile.get_by_id(int(destination.profile_id))
        if profile is None:
            raise RuntimeError(
                f'Destination 서버 프로필을 찾을 수 없습니다. profile_id={destination.profile_id}'
            )
        destination_dict = resolve_destination_config(
            destination.as_dict(), profile.as_dict(),
        )
        rate_limit_count = destination.rate_limit_count or 0
        rate_limit_period = destination.rate_limit_period or 1

        if item_override is not None:
            item_dict = dict(item_override)
        elif fp_item_id is not None:
            db_item = ModelFPItem.get_by_id(int(fp_item_id))
            if db_item is None:
                raise RuntimeError(
                    f'GDS 변경 이벤트를 찾을 수 없습니다. fp_item_id={fp_item_id}'
                )
            item_dict = db_item.as_dict()
        else:
            item_dict = {}

    raw_snapshot = (
        raw_override if isinstance(raw_override, dict)
        else item_dict.get('data', {})
    )
    if not isinstance(raw_snapshot, dict):
        raw_snapshot = {}

    # 단건 실행과 재시도에 이벤트 파일/폴더 메타데이터를 동일하게 제공한다.
    item_dict = normalize_event_item(item_dict, raw_snapshot)

    attempt = max(0, int(retry_count or 0))
    max_retries = get_dispatch_max_retries()
    dispatcher = get_dispatcher(destination_dict, get_destination_presets())

    if apply_rate_limit:
        wait_seconds = dispatcher.get_pre_execution_wait_seconds(
            destination_id, rate_limit_count, rate_limit_period,
        )
        if wait_seconds > 0:
            stage = dispatcher.worker_queue_stage or 'RATE_LIMIT_WAIT'
            reason = (
                dispatcher.worker_queue_reason
                if dispatcher.worker_queue_stage
                else f'Destination Rate Limit 제한으로 {wait_seconds:.1f}초 대기'
            )
            if job_id is None:
                raise RuntimeError(f'{reason}: {wait_seconds:.1f}초')
            raise DispatchDeferred(
                wait_seconds,
                destination_id,
                stage,
                action_attempts=attempt,
                reason=reason,
            )

    default_timeout = get_default_timeout()

    if job_id is not None and not worker_dispatch:
        set_dispatch_job_progress(
            job_id, worker_id, destination_id, 'REQUESTING',
        )

    try:
        log_data = dispatcher.execute(
            destination_dict,
            item_dict,
            raw_snapshot,
            default_timeout=default_timeout,
        )
        dispatcher.apply_rate_limit(destination_id, log_data, attempt)
    except Exception as exc:
        P.logger.exception(
            'Destination execution failed: destination_id=%s',
            destination_id,
        )
        log_data = _build_dispatch_execution_failure_log(
            dispatcher,
            destination_dict,
            exc,
            fp_item_id=fp_item_id,
            item_data=item_dict,
            raw_data=raw_snapshot,
        )

    if log_data.get('rate_limited'):
        retry_after = float(log_data.get('retry_after') or 1.0)
        log_data['error_message'] = format_dispatch_error(
            log_data.get('status'),
            f'{retry_after:.1f}초 후 재시도 예정',
            log_data.get('status_code'),
        )

    # 요청 단위로 즉시 기록한다. 재시도 응답도 각각 이력에 남긴다.
    if save_log:
        log_data['job_id'] = job_id
        log_data['log_id'] = save_dispatch_log(log_data)
        notify_dispatch_log_updated(log_data.get('fp_item_id'))

    if apply_retries and job_id is not None:
        decision = get_retry_decision(log_data, attempt, max_retries)
        if decision is not None:
            wait_stage = dispatcher.get_retry_wait_stage(decision)
            raise DispatchDeferred(
                decision.wait_seconds,
                destination_id,
                wait_stage,
                action_attempts=attempt + 1,
                reason=decision.reason,
            )

    return log_data


def run_buffered_dispatch_batch(
    jobs: list[dict[str, Any]],
    destination_id: int,
    retry_count: int = 0,
    worker_id: str | None = None,
    update_progress: bool = True,
) -> list[dict[str, Any]]:
    """같은 폴더의 이벤트들을 한 Destination 요청으로 처리하고 이벤트별 이력을 저장한다."""
    if not jobs:
        return []

    with F.app.app_context():
        destination = ModelFPDestination.get_by_id(int(destination_id))
        if destination is None:
            raise RuntimeError(
                f'실행 동작을 찾을 수 없습니다. destination_id={destination_id}'
            )
        profile = getattr(destination, 'profile', None)
        if profile is None:
            profile = ModelFPServerProfile.get_by_id(int(destination.profile_id))
        if profile is None:
            raise RuntimeError(
                f'Destination 서버 프로필을 찾을 수 없습니다. profile_id={destination.profile_id}'
            )
        destination_dict = resolve_destination_config(
            destination.as_dict(), profile.as_dict(),
        )

    folder_key = get_folder_buffer_key(jobs[0].get('item_data') or {})
    if not folder_key or any(
        get_folder_buffer_key(job.get('item_data') or {}) != folder_key
        for job in jobs
    ):
        raise RuntimeError('Destination 배치 이벤트의 부모 폴더가 일치하지 않습니다.')

    events = []
    for job in jobs:
        raw_data = job.get('raw_data') or {}
        if not isinstance(raw_data, dict):
            raw_data = {}
        item_data = normalize_event_item(job.get('item_data'), raw_data)
        events.append({'item_data': item_data, 'raw_data': raw_data})

    dispatcher = get_dispatcher(destination_dict, get_destination_presets())
    # 호출부가 현재 Destination 기준으로 계산한 재시도 횟수를 단일 기준으로 사용한다.
    # action_attempts는 Job의 현재 Destination에만 연결되므로 병렬 형제 동작에 재사용하지 않는다.
    attempt = max(0, int(retry_count or 0))
    wait_seconds = dispatcher.get_pre_execution_wait_seconds(
        destination_id,
        int(destination_dict.get('rate_limit_count') or 0),
        int(destination_dict.get('rate_limit_period') or 1),
    )
    if wait_seconds > 0:
        stage = dispatcher.worker_queue_stage or 'RATE_LIMIT_WAIT'
        reason = (
            dispatcher.worker_queue_reason
            if dispatcher.worker_queue_stage
            else f'Destination Rate Limit 제한으로 {wait_seconds:.1f}초 대기'
        )
        raise DispatchDeferred(
            wait_seconds,
            destination_id,
            stage,
            action_attempts=attempt,
            reason=reason,
        )

    # 병렬 실행에서는 그룹 실행기가 실행 계획 순서별 공통 상태를 관리한다.
    if update_progress:
        for job in jobs:
            set_dispatch_job_progress(
                job.get('id'), worker_id, destination_id, 'REQUESTING',
            )

    try:
        log_results = dispatcher.execute_batch(
            destination_dict,
            events,
            default_timeout=get_default_timeout(),
        )
        if len(log_results) != len(events):
            raise RuntimeError(
                'Destination dispatcher 배치 결과 수가 이벤트 수와 일치하지 않습니다.'
            )
    except Exception as exc:
        P.logger.exception(
            'Buffered destination execution failed: destination_id=%s folder="%s"',
            destination_id, folder_key,
        )
        failure_log = _build_dispatch_execution_failure_log(
            dispatcher, destination_dict, exc,
        )
        log_results = [dict(failure_log) for _ in events]

    for index, log_data in enumerate(log_results):
        try:
            dispatcher.apply_rate_limit(destination_id, log_data, attempt)
        except Exception as exc:
            P.logger.exception(
                'Buffered destination rate-limit processing failed: destination_id=%s',
                destination_id,
            )
            log_results[index] = _build_dispatch_execution_failure_log(
                dispatcher, destination_dict, exc,
            )

    for job, event, log_data in zip(jobs, events, log_results):
        log_data.update({
            'fp_item_id': job.get('fp_item_id'),
            'gds_path': event['item_data'].get('gds_path'),
            'scan_mode': event['item_data'].get('scan_mode'),
            'local_path': dispatcher.get_event_local_path(
                destination_dict, event['item_data'],
            ),
            'context_data': {
                'item': event['item_data'],
                'raw': event['raw_data'],
            },
            'destination_id': destination_id,
            'destination_name': destination_dict.get('name') or '',
            'job_id': job.get('id'),
        })
        if log_data.get('rate_limited'):
            retry_after = float(log_data.get('retry_after') or 1.0)
            log_data['error_message'] = format_dispatch_error(
                log_data.get('status'),
                f'{retry_after:.1f}초 후 재시도 예정',
                log_data.get('status_code'),
            )
        log_data['log_id'] = save_dispatch_log(log_data)
        notify_dispatch_log_updated(log_data.get('fp_item_id'))

    max_retries = get_dispatch_max_retries()
    retry_decisions = [
        decision
        for log_data in log_results
        if (
            decision := get_retry_decision(log_data, attempt, max_retries)
        ) is not None
    ]
    if retry_decisions:
        decision = max(retry_decisions, key=lambda item: item.wait_seconds)
        wait_stage = dispatcher.get_retry_wait_stage(decision)
        raise DispatchDeferred(
            decision.wait_seconds,
            destination_id,
            wait_stage,
            action_attempts=attempt + 1,
            reason=decision.reason,
        )

    return log_results
