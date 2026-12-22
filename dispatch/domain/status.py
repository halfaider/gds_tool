"""Dispatch 공통 실행 상태 분류 규칙."""

# 이 상태는 완료/실패가 아닌 진행 또는 제외 상태로 분류한다.
NON_FAILURE_ACTION_STATUSES = (
    'SUCCESS', 'PENDING', 'RUNNING', 'NOT_RUN',
)
RATE_LIMIT_EXECUTION_STAGE = 'CHECKING_RATE_LIMIT'
DISCORD_QUEUE_STAGE = 'DISCORD_QUEUE'
DISCORD_QUEUE_RUNNING_STAGE = 'DISCORD_QUEUE_RUNNING'
DISPATCH_POST_COMMIT_PENDING_SUCCESS = 'POST_COMMIT_PENDING_SUCCESS'
DISPATCH_POST_COMMIT_PENDING_FAILURE = 'POST_COMMIT_PENDING_FAILURE'
DISPATCH_POST_COMMIT_PENDING_STAGES = (
    DISPATCH_POST_COMMIT_PENDING_SUCCESS,
    DISPATCH_POST_COMMIT_PENDING_FAILURE,
)
DEDICATED_QUEUE_STAGES = (
    DISCORD_QUEUE_STAGE,
    DISCORD_QUEUE_RUNNING_STAGE,
)

def is_failed_action_status(status: str | None) -> bool:
    """Destination 실행 상태가 실패 상태인지 판정한다."""
    return status not in NON_FAILURE_ACTION_STATUSES


def classify_group_status(
    job_status: str,
    action_statuses: list[str],
) -> str:
    """그룹 실행 시도와 동작별 최신 상태를 하나의 화면 상태로 변환한다."""
    has_running_action = any(
        status == 'RUNNING' for status in action_statuses
    )
    if job_status == 'RUNNING' or has_running_action:
        return 'RUNNING'
    if job_status == 'PENDING':
        return 'PENDING'

    if action_statuses and all(
        status == 'SUCCESS' for status in action_statuses
    ):
        return 'SUCCESS'

    has_failed_action = any(
        is_failed_action_status(status) for status in action_statuses
    )
    has_success_action = any(
        status == 'SUCCESS' for status in action_statuses
    )
    has_pending_action = any(
        status in ('PENDING', 'NOT_RUN') for status in action_statuses
    )

    if has_failed_action and has_success_action:
        return 'PARTIAL'
    if has_failed_action:
        return 'FAILED'
    if has_pending_action:
        return 'PENDING'
    # 동작이 없는 정상 Job은 빈 실행 계획으로 간주한다.
    return 'SUCCESS' if job_status == 'SUCCESS' else 'PENDING'


def classify_event_status(
    dispatch_status: str | None,
    job_states: list[tuple[str, str | None]],
    action_statuses: list[str],
    has_activity: bool,
) -> str:
    """이벤트의 최신 그룹 작업 및 동작 상태를 공통 우선순위로 분류한다."""
    has_running = any(
        status == 'RUNNING' for status, _stage in job_states
    ) or any(status == 'RUNNING' for status in action_statuses)
    has_active_pending = dispatch_status == 'PENDING' or any(
        status == 'PENDING' for status, _ in job_states
    )
    has_failed_action = any(
        is_failed_action_status(status) for status in action_statuses
    )
    has_success_action = any(
        status == 'SUCCESS' for status in action_statuses
    )
    has_pending_action = any(
        status in ('PENDING', 'NOT_RUN') for status in action_statuses
    )

    if has_running:
        return 'RUNNING'
    if has_active_pending:
        return 'PENDING'
    if has_failed_action and has_success_action:
        return 'PARTIAL'
    if has_failed_action:
        return 'FAILED'
    if has_pending_action:
        return 'PENDING'
    if has_activity:
        return 'SUCCESS'
    return 'PENDING'


def count_action_statuses(action_statuses: list[str]) -> dict[str, int]:
    """Destination 상태 목록을 화면에 표시할 집계값으로 변환한다."""
    return {
        'total': len(action_statuses),
        'success': sum(1 for status in action_statuses if status == 'SUCCESS'),
        'failed': sum(1 for status in action_statuses if is_failed_action_status(status)),
        'running': sum(1 for status in action_statuses if status == 'RUNNING'),
        'pending': sum(
            1 for status in action_statuses if status in ('PENDING', 'NOT_RUN')
        ),
        'skipped': 0,
    }
