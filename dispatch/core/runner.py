"""Destination 실행과 공통 실행 이력 저장."""

from typing import Any

from ...model import ModelFPItem
from ...setup import F, P
from ..config.presets import get_destination_presets
from ..config.profile import resolve_destination_config
from ..destinations.registry import get_dispatcher
from ..domain.metadata import normalize_event_item
from ..domain.paths import get_folder_buffer_key
from ..persistence.logs import save_dispatch_log
from ..persistence.models import ModelFPDestination, ModelFPServerProfile
from ..persistence.transaction import is_transient_database_error
from ..policies.rate_limit import get_retry_decision
from ..transport.http import dispatch_deadline, format_dispatch_error
from ..utils import (
    format_dispatch_log_context,
    format_operation_completion_context,
)
from .events import notify_dispatch_log_updated
from .queue_lifecycle import (
    DispatchDeferred,
    assert_dispatch_job_ownership,
    record_discord_embed_progress,
    set_dispatch_job_progress,
)
from .settings import get_default_timeout, get_dispatch_max_retries


def _log_dispatch_completion(
    destination: dict[str, Any],
    log_data: dict[str, Any],
    job_id: int | None,
    fp_item_id: int | None,
) -> None:
    """실행 단위의 완료 결과를 공통 INFO 로그로 기록한다."""
    P.logger.info(
        'Operation completed: %s status=%s status_code=%s elapsed_ms=%s',
        format_operation_completion_context(destination, job_id, fp_item_id),
        log_data.get('status'),
        log_data.get('status_code'),
        log_data.get('elapsed_ms'),
    )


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


def _get_destination_execution_timeout(
    destination: dict[str, Any], default_timeout: int,
) -> int:
    """Destination 실행 전체에 적용할 timeout을 기존 설정 범위로 정규화한다."""
    try:
        configured = int(destination.get('timeout') or default_timeout or 10)
    except (TypeError, ValueError, OverflowError):
        configured = int(default_timeout or 10)
    return max(1, min(300, configured))


def _load_destination_execution_config(
    destination_id: int,
) -> tuple[dict[str, Any], int, int]:
    """공통 Destination 실행 정보와 사전 Rate Limit 설정을 조회한다."""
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
        destination_config = resolve_destination_config(
            destination.as_dict(), profile.as_dict(),
        )
        rate_limit_count = int(destination.rate_limit_count or 0)
        rate_limit_period = int(destination.rate_limit_period or 1)
    return destination_config, rate_limit_count, rate_limit_period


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
    destination_dict, rate_limit_count, rate_limit_period = (
        _load_destination_execution_config(destination_id)
    )
    with F.app.app_context():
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
    destination_dict['_dispatch_log_context'] = {
        'job_ids': [job_id] if job_id is not None else [],
        'fp_item_ids': [
            fp_item_id if fp_item_id is not None else item_dict.get('id')
        ],
        'batch': False,
    }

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
    if job_id is not None and worker_id is not None:
        assert_dispatch_job_ownership(job_id, worker_id)

    try:
        with dispatch_deadline(_get_destination_execution_timeout(
            destination_dict, default_timeout,
        )):
            log_data = dispatcher.execute(
                destination_dict,
                item_dict,
                raw_snapshot,
                default_timeout=default_timeout,
            )
    except Exception as exc:
        if is_transient_database_error(exc):
            raise
        P.logger.exception(
            'Destination execution failed: %s',
            format_dispatch_log_context(destination_dict),
        )
        log_data = _build_dispatch_execution_failure_log(
            dispatcher,
            destination_dict,
            exc,
            fp_item_id=fp_item_id,
            item_data=item_dict,
            raw_data=raw_snapshot,
        )

    log_data['_dispatch_log_context'] = format_dispatch_log_context(
        destination_dict,
    )
    try:
        dispatcher.apply_rate_limit(destination_id, log_data, attempt)
    except Exception:
        # 외부 요청의 확정 결과를 캐시·Rate Limit 후처리 오류로 덮어쓰지 않는다.
        P.logger.exception(
            'Destination rate-limit post-processing failed: %s status=%s',
            format_dispatch_log_context(destination_dict), log_data.get('status'),
        )
    finally:
        log_data.pop('_dispatch_log_context', None)

    if log_data.get('rate_limited'):
        retry_after = float(log_data.get('retry_after') or 1.0)
        log_data['error_message'] = format_dispatch_error(
            log_data.get('status'),
            f'{retry_after:.1f}초 후 재시도 예정',
            log_data.get('status_code'),
        )

    _log_dispatch_completion(
        destination_dict,
        log_data,
        job_id,
        fp_item_id if fp_item_id is not None else item_dict.get('id'),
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

    destination_dict, _, _ = _load_destination_execution_config(
        destination_id,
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
        event = {'item_data': item_data, 'raw_data': raw_data}
        event['_dispatch_buffer_state'] = dict(job.get('buffer_state') or {})
        if worker_id is not None and job.get('id') is not None:
            def save_embed_progress(
                fingerprint: str,
                indices: list[int],
                job_id: int = int(job['id']),
            ) -> None:
                record_discord_embed_progress(
                    job_id, worker_id, int(destination_id), fingerprint, indices,
                )

            event['_save_embed_progress'] = save_embed_progress
        events.append(event)

    destination_dict['_dispatch_log_context'] = {
        'job_ids': [job.get('id') for job in jobs],
        'fp_item_ids': [
            job.get('fp_item_id')
            if job.get('fp_item_id') is not None
            else (job.get('item_data') or {}).get('id')
            for job in jobs
        ],
        'batch': True,
    }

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
    if worker_id is not None:
        for job in jobs:
            assert_dispatch_job_ownership(int(job['id']), worker_id)

    try:
        default_timeout = get_default_timeout()
        with dispatch_deadline(_get_destination_execution_timeout(
            destination_dict, default_timeout,
        )):
            log_results = dispatcher.execute_batch(
                destination_dict,
                events,
                default_timeout=default_timeout,
            )
        if len(log_results) != len(events):
            raise RuntimeError(
                'Destination dispatcher 배치 결과 수가 이벤트 수와 일치하지 않습니다.'
            )
    except Exception as exc:
        if is_transient_database_error(exc):
            raise
        P.logger.exception(
            'Buffered destination execution failed: %s folder="%s"',
            format_dispatch_log_context(destination_dict), folder_key,
        )
        failure_log = _build_dispatch_execution_failure_log(
            dispatcher, destination_dict, exc,
        )
        log_results = [dict(failure_log) for _ in events]

    for index, log_data in enumerate(log_results):
        log_data['_dispatch_log_context'] = format_dispatch_log_context(
            destination_dict,
        )
        try:
            dispatcher.apply_rate_limit(destination_id, log_data, attempt)
        except Exception:
            # 해당 이벤트의 실제 HTTP 응답 상태를 유지한다.
            P.logger.exception(
                'Buffered Destination rate-limit post-processing failed: '
                '%s current_job_id=%s status=%s',
                format_dispatch_log_context(destination_dict),
                jobs[index].get('id'), log_data.get('status'),
            )
        finally:
            log_data.pop('_dispatch_log_context', None)

    for job, event, log_data in zip(jobs, events, log_results):
        try:
            local_path = dispatcher.get_event_local_path(
                destination_dict, event['item_data'],
            )
        except Exception:
            # 외부 요청이 완료된 뒤 로그 표시용 경로 계산 오류가
            # 성공 결과나 같은 배치의 형제 Job을 실패시키지 않게 한다.
            P.logger.exception(
                'Buffered Destination log path resolution failed: '
                '%s current_job_id=%s',
                format_dispatch_log_context(destination_dict), job.get('id'),
            )
            local_path = None
        log_data.update({
            'fp_item_id': job.get('fp_item_id'),
            'gds_path': event['item_data'].get('gds_path'),
            'scan_mode': event['item_data'].get('scan_mode'),
            'local_path': local_path,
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
        _log_dispatch_completion(
            destination_dict,
            log_data,
            job.get('id'),
            (
                job.get('fp_item_id')
                if job.get('fp_item_id') is not None
                else event['item_data'].get('id')
            ),
        )
        try:
            log_data['log_id'] = save_dispatch_log(log_data)
        except Exception as exc:
            # 한 이벤트의 로그 저장 실패를 형제 Job 전체의 실패로 전파하지 않는다.
            # 결과를 실패로 표시해 해당 Job만 이후 실행을 중단하고,
            # 최종화 시 누락된 destination log로 실패 여부를 확정한다.
            log_data['status'] = 'ERROR'
            log_data['error_message'] = format_dispatch_error(
                'ERROR',
                f'외부 요청 결과를 저장하지 못했습니다: {exc}',
            )
            log_data.pop('log_id', None)
            P.logger.exception(
                'Buffered Destination log persistence failed: %s current_job_id=%s',
                format_dispatch_log_context(destination_dict), job.get('id'),
            )
            continue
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
