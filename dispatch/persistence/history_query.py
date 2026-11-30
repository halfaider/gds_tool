"""Dispatch 이력 상태 필터 SQL."""

from typing import Any

from sqlalchemy import String, and_, cast, or_
from sqlalchemy.orm import aliased

from .models import (
    ModelFPDestination,
    ModelFPDispatchJob,
    ModelFPDispatchLog,
)
from ..domain.status import NON_FAILURE_ACTION_STATUSES, RATE_LIMIT_EXECUTION_STAGE


def build_dispatch_event_status_filters(
    session: Any, item_model: Any,
) -> dict[str, Any]:
    """이벤트 상태 판정과 동일한 우선순위로 SQL 필터를 구성한다."""
    job = ModelFPDispatchJob
    log = aliased(ModelFPDispatchLog)
    newer_log = aliased(ModelFPDispatchLog)
    newer_job = aliased(ModelFPDispatchJob)
    newer_job_log = aliased(ModelFPDispatchLog)
    newer_job_destination = aliased(ModelFPDestination)
    legacy_destination = aliased(ModelFPDestination)
    legacy_job = aliased(ModelFPDispatchJob)
    legacy_job_log = aliased(ModelFPDispatchLog)
    legacy_job_destination = aliased(ModelFPDestination)

    def json_array_contains_id(json_column: Any, item_id: Any) -> Any:
        """JSON 정수 배열에서 정확히 일치하는 ID를 찾는다(SQLite/MySQL 공용)."""
        json_text = cast(json_column, String)
        value = cast(item_id, String)
        return or_(
            json_text == '[' + value + ']',
            json_text.like('%[' + value + ',%'),
            json_text.like('%[' + value + ', %'),
            json_text.like('%, ' + value + ',%'),
            json_text.like('%,' + value + ',%'),
            json_text.like('%, ' + value + ', %'),
            json_text.like('%,' + value + ', %'),
            json_text.like('%, ' + value + ']'),
            json_text.like('%,' + value + ']'),
            json_text.like('%, ' + value + ' ]'),
            json_text.like('%,' + value + ' ]'),
        )

    def job_covers_destination(
        job_item: Any, destination_id: Any,
        job_log: Any, destination: Any,
    ) -> Any:
        """작업 스냅샷 또는 현재 실행 상태에 해당 단계가 포함되는지 확인한다."""
        job_log_exists = session.query(job_log.id).filter(
            job_log.job_id == job_item.id,
            job_log.destination_id == destination_id,
        ).exists()
        enabled_step_exists = session.query(destination.id).filter(
            destination.group_id == job_item.group_id,
            destination.id == destination_id,
            destination.enabled == True,
        ).exists()
        empty_snapshot = or_(
            job_item.destination_ids == [],
            job_item.destination_ids.is_(None),
        )
        return or_(
            json_array_contains_id(job_item.destination_ids, destination_id),
            job_item.start_destination_id == destination_id,
            job_item.current_destination_id == destination_id,
            job_log_exists,
            and_(empty_snapshot, enabled_step_exists),
        )

    has_running = session.query(job.id).filter(
        job.fp_item_id == item_model.id,
        job.status == 'RUNNING',
        or_(
            job.execution_stage.is_(None),
            job.execution_stage != RATE_LIMIT_EXECUTION_STAGE,
        ),
    ).exists()
    has_rate_check = session.query(job.id).filter(
        job.fp_item_id == item_model.id,
        job.status == 'RUNNING',
        job.execution_stage == RATE_LIMIT_EXECUTION_STAGE,
    ).exists()
    has_pending_job = session.query(job.id).filter(
        job.fp_item_id == item_model.id,
        job.status == 'PENDING',
    ).exists()
    has_failed_job = session.query(job.id).filter(
        job.fp_item_id == item_model.id,
        job.status == 'FAILED',
    ).exists()
    has_jobs = session.query(job.id).filter(
        job.fp_item_id == item_model.id,
    ).exists()
    has_logs = session.query(ModelFPDispatchLog.id).filter(
        ModelFPDispatchLog.fp_item_id == item_model.id,
    ).exists()

    # 작업별·Destination별 최신 로그만 상태 판정에 사용한다.
    newer_log_exists = session.query(newer_log.id).filter(
        newer_log.fp_item_id == log.fp_item_id,
        newer_log.destination_id == log.destination_id,
        or_(
            and_(log.job_id.is_(None), newer_log.job_id.is_(None)),
            newer_log.job_id == log.job_id,
        ),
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
        ),
    ).exists()
    latest_logs = session.query(log.id).filter(
        log.fp_item_id == item_model.id,
        ~newer_log_exists,
    )

    # 후속 작업이 같은 단계를 포함하면 이전 실행 로그는 현재 상태에서 제외한다.
    source_job_group_id = session.query(ModelFPDispatchJob.group_id).filter(
        ModelFPDispatchJob.id == log.job_id,
        ModelFPDispatchJob.fp_item_id == log.fp_item_id,
    ).scalar_subquery()
    newer_job_for_action = session.query(newer_job.id).filter(
        newer_job.fp_item_id == log.fp_item_id,
        newer_job.group_id == source_job_group_id,
        newer_job.id > log.job_id,
        job_covers_destination(
            newer_job, log.destination_id,
            newer_job_log, newer_job_destination,
        ),
    ).exists()

    legacy_group_id = session.query(legacy_destination.group_id).filter(
        legacy_destination.id == log.destination_id,
    ).scalar_subquery()
    legacy_job_for_action = session.query(legacy_job.id).filter(
        legacy_job.fp_item_id == log.fp_item_id,
        legacy_job.group_id == legacy_group_id,
        job_covers_destination(
            legacy_job, log.destination_id,
            legacy_job_log, legacy_job_destination,
        ),
    ).exists()

    current_action_log = or_(
        and_(log.job_id.isnot(None), ~newer_job_for_action),
        and_(log.job_id.is_(None), ~legacy_job_for_action),
    )
    current_logs = latest_logs.filter(current_action_log)
    has_failed_log = current_logs.filter(or_(
        log.status.is_(None),
        log.status.notin_(NON_FAILURE_ACTION_STATUSES),
    )).exists()
    has_success_log = current_logs.filter(
        log.status == 'SUCCESS',
    ).exists()

    has_running_or_rate_check = or_(has_running, has_rate_check)
    has_active = or_(has_running_or_rate_check, has_pending_job, item_model.dispatch_status == 'PENDING')
    has_failed = or_(has_failed_job, has_failed_log)
    has_success = has_success_log

    return {
        'RUNNING': has_running,
        'RATE_LIMIT_CHECK': and_(~has_running, has_rate_check),
        'PENDING': and_(~has_running, ~has_rate_check, or_(
            item_model.dispatch_status == 'PENDING', has_pending_job,
        )),
        'FAILED': and_(~has_active, has_failed, ~has_success),
        'PARTIAL': and_(~has_active, has_failed, has_success),
        'SUCCESS': and_(~has_active, ~has_failed, or_(has_jobs, has_logs)),
    }
