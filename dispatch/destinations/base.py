"""Destination Dispatcher가 공유하는 실행 규약."""

from abc import ABC, abstractmethod
from typing import Any

from ..config.template import TemplateRenderer
from ..domain.paths import get_folder_buffer_key
from ..domain.queue import DispatchQueuePolicy
from ..policies.rate_limit import (
    RETRYABLE_STATUS_CODES,
    acquire_rate_limit_slot,
    apply_destination_rate_limit,
    calculate_exponential_backoff,
    get_destination_cooldown_remaining,
)
from ..transport.http import mask_sensitive_url


class BaseDispatcher(ABC):
    """공통 Dispatcher 인터페이스에서 Destination별 요청 동작을 정의한다."""

    worker_queue_policy: DispatchQueuePolicy | None = None
    worker_queue_wait_seconds = 0.2
    worker_queue_reason = '전용 Destination 큐로 작업 전달'
    uses_configured_rate_limit = True

    @property
    def worker_queue_stage(self) -> str | None:
        """전용 큐 정책에서 작업 재개 단계를 반환한다."""
        if self.worker_queue_policy is None:
            return None
        return self.worker_queue_policy.pending_stage

    @abstractmethod
    def execute(
        self,
        destination: dict[str, Any],
        item: dict[str, Any],
        raw: dict[str, Any],
        default_timeout: int = 10,
    ) -> dict[str, Any]:
        """이벤트 하나를 실행하고 공통 로그 구조로 결과를 반환한다."""

    @abstractmethod
    def preview(
        self,
        destination: dict[str, Any],
        item: dict[str, Any],
        raw: dict[str, Any],
    ) -> dict[str, Any]:
        """수동 주입 화면에 표시할 미실행 미리보기를 구성한다."""

    def execute_batch(
        self,
        destination: dict[str, Any],
        events: list[dict[str, Any]],
        default_timeout: int = 10,
    ) -> list[dict[str, Any]]:
        """기본 배치 정책은 각 이벤트를 독립적으로 실행한다."""
        return [
            self.execute(
                destination,
                event.get('item_data') or {},
                event.get('raw_data') or {},
                default_timeout=default_timeout,
            )
            for event in events
        ]

    def _execute_parent_folder_batch(
        self,
        destination: dict[str, Any],
        events: list[dict[str, Any]],
        default_timeout: int,
    ) -> list[dict[str, Any]]:
        """같은 부모 폴더의 이벤트를 하나의 스캔으로 실행한다."""
        if not events:
            return []

        folder_key = get_folder_buffer_key(events[0].get('item_data') or {})
        if not folder_key or any(
            get_folder_buffer_key(event.get('item_data') or {}) != folder_key
            for event in events
        ):
            raise ValueError('Destination 배치 이벤트의 부모 폴더가 일치하지 않습니다.')

        batch_item = dict(events[-1].get('item_data') or {})
        batch_item['gds_path'] = folder_key
        batch_item['_dispatch_is_batch'] = True
        result = self.execute(
            destination,
            batch_item,
            events[-1].get('raw_data') or {},
            default_timeout=default_timeout,
        )
        return [dict(result) for _ in events]

    def get_pre_execution_wait_seconds(
        self,
        destination_id: int,
        rate_limit_count: int,
        rate_limit_period: int,
    ) -> float:
        """Destination 쿨다운을 반환하거나 설정된 요청 슬롯을 확보한다."""
        wait_seconds = get_destination_cooldown_remaining(destination_id)
        if wait_seconds <= 0:
            wait_seconds = acquire_rate_limit_slot(
                destination_id,
                rate_limit_count if self.uses_configured_rate_limit else 0,
                rate_limit_period,
            )
        return max(0.0, float(wait_seconds or 0.0))

    def apply_rate_limit(
        self,
        destination_id: int,
        log_data: dict[str, Any],
        retry_count: int,
    ) -> None:
        """공통 HTTP Rate Limit 응답 처리를 적용한다."""
        if (
            log_data.get('status_code') in RETRYABLE_STATUS_CODES
            and not log_data.get('retry_after')
        ):
            log_data['retry_after'] = calculate_exponential_backoff(retry_count)
        apply_destination_rate_limit(destination_id, log_data)

    def get_retry_wait_stage(self, decision: Any) -> str:
        """실패한 요청에 적용할 공통 재시도 단계를 선택한다."""
        if decision.kind == 'rate_limit' and decision.status_code == 429:
            return 'RATE_LIMIT_WAIT'
        return 'RETRY_WAIT'

    def get_event_local_path(
        self, destination: dict[str, Any], item: dict[str, Any],
    ) -> str | None:
        """이벤트 로그에 사용할 변환된 로컬 경로를 반환한다."""
        return TemplateRenderer.apply_path_rules(
            item.get('gds_path') or '',
            path_rules=destination.get('path_rules'),
        )

    def get_failure_log_fields(
        self, destination: dict[str, Any],
    ) -> dict[str, Any]:
        """Dispatcher 외부에서 발생한 실패를 위한 안전한 요청 메타데이터를 반환한다."""
        connection = (destination.get('server_config') or {}).get('connection') or {}
        request_url = connection.get('url') or destination.get('url_template') or ''
        return {
            'request_method': (destination.get('method') or 'POST').upper(),
            'request_url': mask_sensitive_url(request_url),
        }
