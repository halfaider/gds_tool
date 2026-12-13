"""Discord Dispatch 전용 Rate Limit 정책."""

import json
from typing import Any

from ....setup import P
from ...cache import get_dispatch_cache
from ..base import BaseDispatcher
from ..execution import execute_http_request
from ...transport.http import format_dispatch_error, parse_float
from ...config.template import TemplateRenderer
from ...domain.queue import DispatchQueuePolicy
from ...domain.status import DISCORD_QUEUE_STAGE, DISCORD_QUEUE_RUNNING_STAGE
from ...policies.rate_limit import (
    RETRYABLE_STATUS_CODES,
    calculate_exponential_backoff,
    get_cache_cooldown_remaining,
    get_destination_cooldown_remaining,
    set_cache_cooldown,
    apply_destination_rate_limit,
)


def _render_discord_request(
    destination_dict: dict[str, Any], item_dict: dict[str, Any],
    raw_data: dict[str, Any] | None = None,
    batch_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Discord Webhook의 고정 요청 형식을 적용하고 사용자 입력을 렌더링한다."""
    normalized_destination = dict(destination_dict)
    # Discord Webhook은 프로필에 저장된 메서드·Body 형식과 무관하게 POST JSON을 사용한다.
    normalized_destination['method'] = 'POST'
    normalized_destination['body_type'] = 'json'
    server_config = normalized_destination.get('server_config') or {}
    server_config = dict(server_config)
    normalized_destination['server_config'] = server_config
    return TemplateRenderer().render_request(
        normalized_destination,
        item_dict,
        raw_data=raw_data,
        batch_events=batch_events,
    )


def dispatch_discord_batch(
    destination_dict: dict[str, Any],
    events: list[dict[str, Any]],
    default_timeout: int = 10,
) -> list[dict[str, Any]]:
    """여러 이벤트의 Discord embed를 최대 10개 단위의 HTTP 요청으로 전송한다."""
    if not events:
        return []

    rendered_events = []
    for event in events:
        item_data = event.get('item_data') or {}
        raw_data = event.get('raw_data') or {}
        rendered = _render_discord_request(
            destination_dict, item_data, raw_data=raw_data,
        )
        if rendered['body_type'] != 'json':
            raise ValueError('Discord 배치 Dispatch은 JSON Body 형식이어야 합니다.')
        payload = json.loads(rendered['body'] or '{}')
        if not isinstance(payload, dict) or not isinstance(payload.get('embeds'), list):
            raise ValueError('Discord 배치 Body에는 embeds 배열이 필요합니다.')
        rendered_events.append((event, rendered, payload))

    first_rendered = rendered_events[0][1]
    request_signature = (
        first_rendered['method'],
        first_rendered['url'],
        first_rendered['headers'],
        first_rendered['params'],
        first_rendered['body_type'],
    )
    for _, rendered, _ in rendered_events[1:]:
        signature = (
            rendered['method'],
            rendered['url'],
            rendered['headers'],
            rendered['params'],
            rendered['body_type'],
        )
        if signature != request_signature:
            raise ValueError('Discord 배치 이벤트의 URL 또는 요청 설정이 일치하지 않습니다.')

    base_payload_fields = {
        key: value
        for key, value in rendered_events[0][2].items()
        if key != 'embeds'
    }
    for _, _, payload in rendered_events[1:]:
        payload_fields = {
            key: value for key, value in payload.items() if key != 'embeds'
        }
        if payload_fields != base_payload_fields:
            raise ValueError(
                'Discord 배치 이벤트의 embeds 이외 Body 항목은 모두 같아야 합니다.'
            )

    embed_entries = []
    for index, (event, _, payload) in enumerate(rendered_events):
        for embed in payload['embeds']:
            embed_entries.append((index, embed))
    if not embed_entries:
        raise ValueError('Discord 배치에 전송할 embed가 없습니다.')

    base_payload = dict(rendered_events[0][2])
    results: list[dict[str, Any] | None] = [None] * len(events)
    first_event = events[0]
    first_item = first_event.get('item_data') or {}
    first_raw = first_event.get('raw_data') or {}

    for offset in range(0, len(embed_entries), 10):
        chunk = embed_entries[offset:offset + 10]
        payload = dict(base_payload)
        payload['embeds'] = [embed for _, embed in chunk]
        chunk_rendered = dict(first_rendered)
        chunk_rendered['body'] = json.dumps(payload, ensure_ascii=False)
        log_data = execute_http_request(
            destination_dict,
            first_item,
            raw_data=first_raw,
            default_timeout=default_timeout,
            rendered_request=chunk_rendered,
            request_step='send',
            batch_events=events,
        )
        if log_data.get('status') != 'SUCCESS' or log_data.get('rate_limited'):
            # 실패한 청크 이후 요청은 중단하고, 남은 이벤트도 같은 실패로 처리한다.
            # 여러 청크에 걸친 이벤트는 어느 한 청크라도 실패하면 최종 실패여야 한다.
            failed_indices = {
                event_index for event_index, _ in embed_entries[offset:]
            }
            for event_index in failed_indices:
                results[event_index] = dict(log_data)
            break

        affected_indices = {event_index for event_index, _ in chunk}
        for event_index in affected_indices:
            results[event_index] = dict(log_data)

    return [
        result or {
            'status': 'ERROR',
            'error_message': format_dispatch_error(
                'ERROR', 'Discord 배치 요청 결과가 없습니다.',
            ),
            'status_code': None,
            'request_method': 'POST',
            'request_url': '',
            'request_headers': '{}',
            'request_body': '',
            'response_data': '',
            'elapsed_ms': 0,
        }
        for result in results
    ]


def get_discord_global_wait_seconds() -> float:
    """Discord 전역 Rate Limit의 남은 대기 시간을 반환한다."""
    return get_cache_cooldown_remaining('discord:global_until')


def set_discord_global_cooldown(wait_seconds: float) -> None:
    """Discord 전역 Rate Limit 종료 시각을 캐시에 저장한다."""
    set_cache_cooldown('discord:global_until', wait_seconds)


def _get_discord_bucket_key(destination_id: int | None) -> str | None:
    """Dispatch ID에 연결된 Discord 제한 버킷 캐시 키를 반환한다."""
    if destination_id is None:
        return None
    value = get_dispatch_cache().get(
        f'discord:destination_bucket:{destination_id}',
    )
    if isinstance(value, bytes):
        try:
            value = value.decode('utf-8')
        except UnicodeError:
            return None
    return str(value) if value else None


def _remember_discord_bucket(
    destination_id: int | None, rate_data: dict[str, Any],
) -> str | None:
    """응답의 bucket/resource 조합을 Dispatch에 연결하고 공용 키를 반환한다."""
    bucket = str(rate_data.get('bucket') or '').strip()[:128]
    resource = str(rate_data.get('resource') or '').strip()[:128]
    if not bucket:
        return _get_discord_bucket_key(destination_id)

    bucket_key = f'{bucket}:{resource}' if resource else bucket
    if destination_id is not None:
        get_dispatch_cache().set(
            f'discord:destination_bucket:{destination_id}',
            bucket_key,
            ttl_seconds=86400,
        )
    return bucket_key


def get_discord_wait_seconds(destination_id: int | None) -> float:
    """Discord 전역·버킷·Dispatch별 제한 중 가장 긴 대기 시간을 반환한다."""
    bucket_key = _get_discord_bucket_key(destination_id)
    bucket_wait = (
        get_cache_cooldown_remaining(f'discord:bucket:{bucket_key}')
        if bucket_key else 0.0
    )
    return max(
        get_discord_global_wait_seconds(),
        get_destination_cooldown_remaining(destination_id),
        bucket_wait,
    )


def apply_discord_rate_limit(
    destination_id: int | None, log_data: dict[str, Any],
) -> None:
    """Discord 응답 헤더의 bucket/resource/global 제한을 캐시에 반영한다."""
    rate_data = log_data.get('_rate_limit') or {}
    bucket_key = _remember_discord_bucket(destination_id, rate_data)
    apply_destination_rate_limit(destination_id, log_data)
    wait_seconds = 0.0

    if log_data.get('status_code') == 429:
        wait_seconds = parse_float(log_data.get('retry_after')) or 1.0
        scope = str(rate_data.get('scope') or '').lower()
        if rate_data.get('global') or scope == 'global':
            set_discord_global_cooldown(wait_seconds)
    elif log_data.get('reset_after'):
        wait_seconds = parse_float(log_data['reset_after']) or 0.0

    if bucket_key and wait_seconds > 0:
        set_cache_cooldown(f'discord:bucket:{bucket_key}', wait_seconds)

    log_data.pop('_rate_limit', None)
    log_data.pop('reset_after', None)


class DiscordDispatcher(BaseDispatcher):
    """전용 대기열과 버킷 제한을 사용하는 Discord 어댑터."""

    worker_queue_policy = DispatchQueuePolicy(
        pending_stage=DISCORD_QUEUE_STAGE,
        running_stage=DISCORD_QUEUE_RUNNING_STAGE,
        max_batch_size=10,
    )
    worker_queue_wait_seconds = 0.2
    worker_queue_reason = 'Discord 공용 큐로 작업 전달'
    worker_count = 1
    uses_configured_rate_limit = False

    def execute(
        self, destination: dict[str, Any], item: dict[str, Any],
        raw: dict[str, Any], default_timeout: int = 10,
    ) -> dict[str, Any]:
        return execute_http_request(
            destination_dict=destination,
            item_dict=item,
            raw_data=raw,
            default_timeout=default_timeout,
            request_step='send',
            rendered_request=_render_discord_request(
                destination, item, raw_data=raw,
            ),
        )

    def execute_batch(
        self, destination: dict[str, Any], events: list[dict[str, Any]],
        default_timeout: int = 10,
    ) -> list[dict[str, Any]]:
        return dispatch_discord_batch(
            destination, events, default_timeout=default_timeout,
        )

    def preview(
        self, destination: dict[str, Any], item: dict[str, Any],
        raw: dict[str, Any],
    ) -> dict[str, Any]:
        return _render_discord_request(
            destination, item, raw_data=raw,
        )

    def get_pre_execution_wait_seconds(
        self, destination_id: int, rate_limit_count: int,
        rate_limit_period: int,
    ) -> float:
        return get_discord_wait_seconds(destination_id)

    def apply_rate_limit(
        self, destination_id: int, log_data: dict[str, Any], retry_count: int,
    ) -> None:
        retry_after = parse_float(log_data.get('retry_after'))
        if (
            log_data.get('status_code') in RETRYABLE_STATUS_CODES
            and (retry_after is None or retry_after <= 0)
        ):
            wait_seconds = calculate_exponential_backoff(retry_count)
            log_data['retry_after'] = wait_seconds
            log_data['retry_after_source'] = 'exponential_backoff'
            P.logger.debug(
                'Discord retry delay fallback selected: source=exponential_backoff '
                'retry_count=%s wait=%.3fs',
                retry_count, wait_seconds,
            )
        apply_discord_rate_limit(destination_id, log_data)

    def get_retry_wait_stage(self, decision: Any) -> str:
        return self.worker_queue_stage
