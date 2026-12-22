"""Dispatch 이력 상태 필터 SQL."""

from typing import Any

from sqlalchemy import and_, func, literal, or_
from sqlalchemy.orm import aliased

from ..domain.status import NON_FAILURE_ACTION_STATUSES
from .models import (
    ModelFPDestination,
    ModelFPDispatchJob,
    ModelFPDispatchLog,
)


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
    *correlate_froms: Any,
) -> Any:
    """작업 스냅샷 또는 현재 실행 상태에 해당 동작이 포함되는지 확인한다."""
    job_log_exists = session.query(job_log.id).filter(
        job_log.job_id == job_item.id,
        job_log.destination_id == destination_id,
    ).correlate(job_item, *correlate_froms).exists()
    start_destination = aliased(ModelFPDestination)
    start_order = session.query(start_destination.sort_order).filter(
        start_destination.id == job_item.start_destination_id,
        start_destination.group_id == job_item.group_id,
    ).correlate(job_item).scalar_subquery()
    enabled_step_exists = session.query(destination.id).filter(
        destination.group_id == job_item.group_id,
        destination.id == destination_id,
        destination.enabled == True,
        or_(
            job_item.start_destination_id.is_(None),
            destination.sort_order >= start_order,
        ),
    ).correlate(job_item, *correlate_froms).exists()
    empty_snapshot = or_(
        job_item.destination_ids == [],
        job_item.destination_ids.is_(None),
    )
    return or_(
        _json_array_contains_id(
            session, job_item, destination_id, *correlate_froms,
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
    # Job와 Log는 그룹 삭제 후에도 이력으로 보존되므로 그룹 테이블 존재 여부와
    # 관계없이 이벤트의 현재 실행 상태를 판정한다.
    has_running = session.query(job.id).filter(
        job.fp_item_id == item_model.id,
        job.status == 'RUNNING',
    ).correlate(item_model).exists()
    has_pending_job = session.query(job.id).filter(
        job.fp_item_id == item_model.id,
        job.status == 'PENDING',
    ).correlate(item_model).exists()
    # 요청 로그가 저장되기 전에 현재 동작에서 실패한 Job도 동작 실패로 집계한다.
    newer_failed_action_job_exists = session.query(newer_event_job.id).filter(
        newer_event_job.fp_item_id == job.fp_item_id,
        newer_event_job.group_id == job.group_id,
        newer_event_job.id > job.id,
        _job_covers_destination(
            session,
            newer_event_job,
            job.current_destination_id,
            newer_job_log,
            newer_job_destination,
            job,
        ),
    ).correlate(job).exists()
    current_destination_log_exists = session.query(
        ModelFPDispatchLog.id,
    ).filter(
        ModelFPDispatchLog.job_id == job.id,
        ModelFPDispatchLog.destination_id == job.current_destination_id,
    ).correlate(job).exists()
    has_failed_job = session.query(job.id).filter(
        job.fp_item_id == item_model.id,
        job.status == 'FAILED',
        job.current_destination_id.isnot(None),
        ~current_destination_log_exists,
        ~newer_failed_action_job_exists,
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
    legacy_group_id = session.query(legacy_destination.group_id).filter(
        legacy_destination.id == log.destination_id,
    ).correlate(log).scalar_subquery()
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
    # 현재 그룹/실행 동작 설정이 삭제된 이력도 Job 또는 fp_item에 연결되어 있으면
    # 상태 필터에 포함한다.
    current_logs = latest_logs.filter(current_action_log)
    has_failed_log = current_logs.filter(or_(
        log.status.is_(None),
        log.status.notin_(NON_FAILURE_ACTION_STATUSES),
    )).exists()
    has_success_log = current_logs.filter(
        log.status == 'SUCCESS',
    ).exists()

    # 최신 Job 스냅샷에 포함됐지만 아직 로그가 없는 동작은 실행 대기 상태다.
    pending_job = aliased(ModelFPDispatchJob)
    pending_action_ids = func.json_each(
        pending_job.destination_ids,
    ).table_valued('value', 'type').alias()
    pending_action_log = aliased(ModelFPDispatchLog)
    pending_newer_job = aliased(ModelFPDispatchJob)
    pending_newer_job_log = aliased(ModelFPDispatchLog)
    pending_newer_destination = aliased(ModelFPDestination)

    pending_newer_job_covers_action = _job_covers_destination(
        session,
        pending_newer_job,
        pending_action_ids.c.value,
        pending_newer_job_log,
        pending_newer_destination,
        pending_job,
        pending_action_ids,
    )
    pending_newer_job_exists = session.query(
        pending_newer_job.id,
    ).filter(
        pending_newer_job.fp_item_id == pending_job.fp_item_id,
        pending_newer_job.group_id == pending_job.group_id,
        pending_newer_job.id > pending_job.id,
        pending_newer_job_covers_action,
    ).correlate(pending_job, pending_action_ids).exists()
    pending_action_log_exists = session.query(
        pending_action_log.id,
    ).filter(
        pending_action_log.job_id == pending_job.id,
        pending_action_log.destination_id == pending_action_ids.c.value,
    ).correlate(pending_job, pending_action_ids).exists()
    has_pending_snapshot_action = session.query(
        pending_job.id,
    ).select_from(
        pending_action_ids,
    ).filter(
        pending_job.fp_item_id == item_model.id,
        pending_action_ids.c.type == 'integer',
        ~pending_newer_job_exists,
        ~pending_action_log_exists,
        or_(
            pending_job.status != 'FAILED',
            pending_job.current_destination_id.is_(None),
            pending_job.current_destination_id != pending_action_ids.c.value,
        ),
    ).correlate(item_model).exists()

    # 스냅샷이 없는 구버전 Job은 당시 그룹에 남아 있는 활성 동작으로 보완한다.
    empty_pending_job = aliased(ModelFPDispatchJob)
    empty_pending_destination = aliased(ModelFPDestination)
    empty_pending_start_destination = aliased(ModelFPDestination)
    empty_pending_start_order = session.query(
        empty_pending_start_destination.sort_order,
    ).filter(
        empty_pending_start_destination.id == empty_pending_job.start_destination_id,
        empty_pending_start_destination.group_id == empty_pending_job.group_id,
    ).correlate(empty_pending_job).scalar_subquery()
    empty_pending_log = aliased(ModelFPDispatchLog)
    empty_pending_newer_job = aliased(ModelFPDispatchJob)
    empty_pending_newer_log = aliased(ModelFPDispatchLog)
    empty_pending_newer_destination = aliased(ModelFPDestination)
    empty_pending_newer_covers_action = _job_covers_destination(
        session,
        empty_pending_newer_job,
        empty_pending_destination.id,
        empty_pending_newer_log,
        empty_pending_newer_destination,
        empty_pending_job,
        empty_pending_destination,
    )
    empty_pending_newer_job_exists = session.query(
        empty_pending_newer_job.id,
    ).filter(
        empty_pending_newer_job.fp_item_id == empty_pending_job.fp_item_id,
        empty_pending_newer_job.group_id == empty_pending_job.group_id,
        empty_pending_newer_job.id > empty_pending_job.id,
        empty_pending_newer_covers_action,
    ).correlate(
        empty_pending_job,
        empty_pending_destination,
    ).exists()
    empty_pending_log_exists = session.query(
        empty_pending_log.id,
    ).filter(
        empty_pending_log.job_id == empty_pending_job.id,
        empty_pending_log.destination_id == empty_pending_destination.id,
    ).correlate(
        empty_pending_job,
        empty_pending_destination,
    ).exists()
    has_pending_empty_snapshot_action = session.query(
        empty_pending_job.id,
    ).filter(
        empty_pending_job.fp_item_id == item_model.id,
        or_(
            empty_pending_job.destination_ids == [],
            empty_pending_job.destination_ids.is_(None),
        ),
        empty_pending_destination.group_id == empty_pending_job.group_id,
        empty_pending_destination.enabled == True,
        or_(
            empty_pending_job.start_destination_id.is_(None),
            empty_pending_destination.sort_order >= empty_pending_start_order,
        ),
        ~empty_pending_newer_job_exists,
        ~empty_pending_log_exists,
        or_(
            empty_pending_job.status != 'FAILED',
            empty_pending_job.current_destination_id.is_(None),
            empty_pending_job.current_destination_id != empty_pending_destination.id,
        ),
    ).correlate(item_model).exists()
    has_pending_action = or_(
        has_pending_snapshot_action,
        has_pending_empty_snapshot_action,
    )

    has_active = or_(has_running, has_pending_job, item_model.dispatch_status == 'PENDING')
    has_failed = or_(has_failed_job, has_failed_log)
    has_success = has_success_log
    has_unstarted_action = and_(
        has_pending_action,
        ~has_failed,
    )

    return {
        'RUNNING': has_running,
        'PENDING': and_(~has_running, or_(
            item_model.dispatch_status == 'PENDING',
            has_pending_job,
            has_unstarted_action,
        )),
        'FAILED': and_(
            ~has_active,
            has_failed,
            ~and_(has_failed, has_success),
        ),
        'PARTIAL': and_(~has_active, has_failed, has_success),
        'SUCCESS': and_(
            ~has_active,
            ~has_failed,
            ~has_pending_action,
            or_(has_jobs, has_logs),
        ),
    }
