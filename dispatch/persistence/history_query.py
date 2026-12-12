"""Dispatch 이력 상태 필터 SQL."""

from typing import Any

from sqlalchemy import and_, func, literal, or_
from sqlalchemy.orm import aliased

from .models import (
    ModelFPDestination,
    ModelFPDispatchGroup,
    ModelFPDispatchJob,
    ModelFPDispatchLog,
)
from ..domain.status import NON_FAILURE_ACTION_STATUSES


def _json_array_contains_id(
    session: Any,
    job_item: Any,
    item_id: Any,
    *correlate_froms: Any,
) -> Any:
    """SQLite JSON 배열에서 정수 ID가 정확히 포함되는지 확인한다."""
    json_values = func.json_each(job_item.destination_ids).table_valued(
        'value', 'type',
    ).alias()
    return session.query(literal(1)).select_from(
        json_values,
    ).filter(
        json_values.c.type == 'integer',
        json_values.c.value == item_id,
    ).correlate(job_item, *correlate_froms).exists()


def _job_covers_destination(
    session: Any,
    job_item: Any,
    destination_id: Any,
    job_log: Any,
    destination: Any,
    source_log: Any,
) -> Any:
    """작업 스냅샷 또는 현재 실행 상태에 해당 동작이 포함되는지 확인한다."""
    job_log_exists = session.query(job_log.id).filter(
        job_log.job_id == job_item.id,
        job_log.destination_id == destination_id,
    ).correlate(job_item, source_log).exists()
    enabled_step_exists = session.query(destination.id).filter(
        destination.group_id == job_item.group_id,
        destination.id == destination_id,
        destination.enabled == True,
    ).correlate(job_item, source_log).exists()
    empty_snapshot = or_(
        job_item.destination_ids == [],
        job_item.destination_ids.is_(None),
    )
    return or_(
        _json_array_contains_id(
            session, job_item, destination_id, source_log,
        ),
        job_item.start_destination_id == destination_id,
        job_item.current_destination_id == destination_id,
        job_log_exists,
        and_(empty_snapshot, enabled_step_exists),
    )


def build_dispatch_event_status_filters(
    session: Any, item_model: Any,
) -> dict[str, Any]:
    """이벤트 상태 판정과 동일한 우선순위로 SQL 필터를 구성한다."""
    job = ModelFPDispatchJob
    log = aliased(ModelFPDispatchLog)
    newer_log = aliased(ModelFPDispatchLog)
    newer_log_job = aliased(ModelFPDispatchJob)
    newer_job = aliased(ModelFPDispatchJob)
    source_job = aliased(ModelFPDispatchJob)
    newer_event_job = aliased(ModelFPDispatchJob)
    newer_job_log = aliased(ModelFPDispatchLog)
    newer_job_destination = aliased(ModelFPDestination)
    legacy_destination = aliased(ModelFPDestination)
    legacy_job = aliased(ModelFPDispatchJob)
    legacy_job_log = aliased(ModelFPDispatchLog)
    legacy_job_destination = aliased(ModelFPDestination)
    active_job_group = aliased(ModelFPDispatchGroup)
    active_log_job_group = aliased(ModelFPDispatchGroup)
    active_legacy_group = aliased(ModelFPDispatchGroup)

    active_job_group_exists = session.query(active_job_group.id).filter(
        active_job_group.id == job.group_id,
    ).correlate(job).exists()
    has_running = session.query(job.id).filter(
        job.fp_item_id == item_model.id,
        job.status == 'RUNNING',
        active_job_group_exists,
    ).correlate(item_model).exists()
    has_pending_job = session.query(job.id).filter(
        job.fp_item_id == item_model.id,
        job.status == 'PENDING',
        active_job_group_exists,
    ).correlate(item_model).exists()
    # 같은 그룹의 더 최신 작업이 있으면 이전 작업의 실패 상태는 현재 상태에서 제외한다.
    newer_group_job_exists = session.query(newer_event_job.id).filter(
        newer_event_job.fp_item_id == job.fp_item_id,
        newer_event_job.group_id == job.group_id,
        newer_event_job.id > job.id,
    ).correlate(job).exists()
    has_failed_job = session.query(job.id).filter(
        job.fp_item_id == item_model.id,
        job.status == 'FAILED',
        active_job_group_exists,
        ~newer_group_job_exists,
    ).correlate(item_model).exists()
    has_jobs = session.query(job.id).filter(
        job.fp_item_id == item_model.id,
    ).correlate(item_model).exists()
    has_logs = session.query(ModelFPDispatchLog.id).filter(
        ModelFPDispatchLog.fp_item_id == item_model.id,
    ).correlate(item_model).exists()

    # 유효한 Job 참조가 없는 로그는 상세 집계와 동일하게 하나의 레거시 이력으로 취급한다.
    source_job_exists = session.query(source_job.id).filter(
        source_job.id == log.job_id,
        source_job.fp_item_id == log.fp_item_id,
    ).correlate(log).exists()
    newer_log_job_exists = session.query(newer_log_job.id).filter(
        newer_log_job.id == newer_log.job_id,
        newer_log_job.fp_item_id == newer_log.fp_item_id,
    ).correlate(newer_log).exists()
    source_job_group_id = session.query(source_job.group_id).filter(
        source_job.id == log.job_id,
        source_job.fp_item_id == log.fp_item_id,
    ).correlate(log).scalar_subquery()
    source_job_group_exists = session.query(active_log_job_group.id).filter(
        active_log_job_group.id == source_job_group_id,
    ).correlate(log).exists()
    legacy_group_id = session.query(legacy_destination.group_id).filter(
        legacy_destination.id == log.destination_id,
    ).correlate(log).scalar_subquery()
    legacy_group_exists = session.query(active_legacy_group.id).filter(
        active_legacy_group.id == legacy_group_id,
    ).correlate(log).exists()
    active_log_group_scope = or_(
        and_(source_job_exists, source_job_group_exists),
        and_(~source_job_exists, legacy_group_exists),
    )
    same_log_scope = or_(
        and_(
            source_job_exists,
            newer_log.job_id == log.job_id,
            newer_log_job_exists,
        ),
        and_(~source_job_exists, ~newer_log_job_exists),
    )

    # 작업별·Destination별 최신 로그만 상태 판정에 사용한다.
    newer_log_exists = session.query(newer_log.id).filter(
        newer_log.fp_item_id == log.fp_item_id,
        newer_log.destination_id == log.destination_id,
        same_log_scope,
        or_(
            newer_log.created_time > log.created_time,
            and_(
                newer_log.created_time == log.created_time,
                newer_log.id > log.id,
            ),
            and_(
                log.created_time.is_(None),
                newer_log.created_time.isnot(None),
            ),
            and_(
                log.created_time.is_(None),
                newer_log.created_time.is_(None),
                newer_log.id > log.id,
            ),
        ),
    ).correlate(log).exists()
    latest_logs = session.query(log.id).filter(
        log.fp_item_id == item_model.id,
        ~newer_log_exists,
    ).correlate(item_model)

    # 후속 작업이 같은 동작을 포함하면 이전 실행 로그는 현재 상태에서 제외한다.
    newer_job_for_action = session.query(newer_job.id).filter(
        newer_job.fp_item_id == log.fp_item_id,
        newer_job.group_id == source_job_group_id,
        newer_job.id > log.job_id,
        _job_covers_destination(
            session,
            newer_job,
            log.destination_id,
            newer_job_log,
            newer_job_destination,
            log,
        ),
    ).correlate(log).exists()

    legacy_job_for_action = session.query(legacy_job.id).filter(
        legacy_job.fp_item_id == log.fp_item_id,
        legacy_job.group_id == legacy_group_id,
        _job_covers_destination(
            session,
            legacy_job,
            log.destination_id,
            legacy_job_log,
            legacy_job_destination,
            log,
        ),
    ).correlate(log).exists()

    current_action_log = or_(
        and_(
            log.job_id.isnot(None),
            source_job_exists,
            ~newer_job_for_action,
        ),
        and_(
            or_(log.job_id.is_(None), ~source_job_exists),
            ~legacy_job_for_action,
        ),
    )
    current_logs = latest_logs.filter(
        current_action_log,
        active_log_group_scope,
    )
    has_failed_log = current_logs.filter(or_(
        log.status.is_(None),
        log.status.notin_(NON_FAILURE_ACTION_STATUSES),
    )).exists()
    has_success_log = current_logs.filter(
        log.status == 'SUCCESS',
    ).exists()

    has_active = or_(has_running, has_pending_job, item_model.dispatch_status == 'PENDING')
    has_failed = or_(has_failed_job, has_failed_log)
    has_success = has_success_log

    return {
        'RUNNING': has_running,
        'PENDING': and_(~has_running, or_(
            item_model.dispatch_status == 'PENDING', has_pending_job,
        )),
        'FAILED': and_(
            ~has_active,
            has_failed,
            ~and_(has_failed_log, has_success),
        ),
        'PARTIAL': and_(~has_active, has_failed_log, has_success),
        'SUCCESS': and_(~has_active, ~has_failed, or_(has_jobs, has_logs)),
    }
