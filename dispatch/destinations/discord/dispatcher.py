"""Discord Dispatch 전용 Rate Limit 정책."""

import hashlib
import json
import time
from typing import Any

from ....setup import P
from ...cache import get_dispatch_cache
from ...config.template import TemplateRenderer
from ...domain.queue import DispatchQueuePolicy
from ...domain.status import DISCORD_QUEUE_RUNNING_STAGE, DISCORD_QUEUE_STAGE
from ...policies.rate_limit import (
    RETRYABLE_STATUS_CODES,
    apply_destination_rate_limit,
    calculate_exponential_backoff,
    get_cache_cooldown_remaining,
    get_destination_cooldown_remaining,
    set_cache_cooldown,
)
from ...transport.http import (
    format_dispatch_error,
    get_dispatch_deadline_remaining,
    mask_sensitive_url,
    parse_float,
)
from ...utils import format_dispatch_log_context
from ..base import BaseDispatcher
from ..execution import execute_http_request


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
            raise ValueError('Discord 배치 Body에는 embeds 배열이 필요합니다.')  # noqa: TRY004 - 렌더링된 요청 데이터 검증은 ValueError로 통일한다.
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

    if not any(payload['embeds'] for _, _, payload in rendered_events):
        raise ValueError('Discord 배치에 전송할 embed가 없습니다.')

    embed_entries = []
    fingerprints = []
    for index, (event, _, payload) in enumerate(rendered_events):
        fingerprint_data = {
            'request': request_signature,
            'payload': payload,
        }
        fingerprint = hashlib.sha256(
            json.dumps(
                fingerprint_data, ensure_ascii=False, sort_keys=True,
                separators=(',', ':'),
            ).encode('utf-8')
        ).hexdigest()
        fingerprints.append(fingerprint)
        progress_key = f'{int(destination_dict.get("id") or 0)}:{fingerprint}'
        progress_map = next((
            value.get('discord_embed_progress') or {}
            for value in (event.get('_dispatch_buffer_state') or {}).values()
            if isinstance(value, dict) and value.get('_dispatch_internal') is True
        ), {})
        progress = progress_map.get(progress_key) or []
        already_sent = {
            int(value) for value in progress
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0
        }
        for embed_index, embed in enumerate(payload['embeds']):
            if embed_index not in already_sent:
                embed_entries.append((index, embed_index, embed))
    if not embed_entries:
        return [{
            'status': 'SUCCESS',
            'status_code': 204,
            'request_method': 'POST',
            'request_url': mask_sensitive_url(first_rendered['url']),
            'request_headers': '{}',
            'request_body': '',
            'response_data': '',
            'error_message': '',
            'elapsed_ms': 0,
        } for _ in events]

    base_payload = dict(rendered_events[0][2])
    results: list[dict[str, Any] | None] = [None] * len(events)
    first_event = events[0]
    first_item = first_event.get('item_data') or {}
    first_raw = first_event.get('raw_data') or {}
    template_batch_events = [
        {
            'item_data': event.get('item_data') or {},
            'raw_data': event.get('raw_data') or {},
        }
        for event in events
    ]

    for offset in range(0, len(embed_entries), 10):
        chunk = embed_entries[offset:offset + 10]
        payload = dict(base_payload)
        payload['embeds'] = [embed for _, _, embed in chunk]
        chunk_rendered = dict(first_rendered)
        chunk_rendered['body'] = json.dumps(payload, ensure_ascii=False)
        log_data = execute_http_request(
            destination_dict,
            first_item,
            raw_data=first_raw,
            default_timeout=default_timeout,
            rendered_request=chunk_rendered,
            request_step='send',
            batch_events=template_batch_events,
        )
        request_succeeded = (
            log_data.get('status') == 'SUCCESS'
            and not log_data.get('rate_limited')
        )
        affected_indices: dict[int, list[int]] = {}
        if request_succeeded:
            for event_index, embed_index, _ in chunk:
                affected_indices.setdefault(event_index, []).append(embed_index)
            for event_index, sent_indices in affected_indices.items():
                event = rendered_events[event_index][0]
                save_progress = event.get('_save_embed_progress')
                if callable(save_progress):
                    save_progress(fingerprints[event_index], sent_indices)
                results[event_index] = dict(log_data)

        rate_limit_error = None
        try:
            apply_discord_rate_limit(
                int(destination_dict.get('id') or 0) or None,
                log_data,
            )
        except Exception as exc:
            rate_limit_error = exc
            P.logger.exception(
                'Discord chunk rate-limit update failed: %s chunk=%s',
                format_dispatch_log_context(destination_dict), offset // 10 + 1,
            )

        if not request_succeeded:
            # 실패 청크에 포함된 이벤트만 실패 처리한다. 이후 청크의 이벤트는
            # 요청을 받지 않았으므로 NETWORK_ERROR로 반환해 별도 재시도한다.
            failed_indices = {event_index for event_index, _, _ in chunk}
            unattempted_indices = {
                event_index
                for event_index, _, _ in embed_entries[offset + len(chunk):]
            } - failed_indices
            for event_index in failed_indices:
                results[event_index] = dict(log_data)
            for event_index in unattempted_indices:
                results[event_index] = {
                    **log_data,
                    'status': 'NETWORK_ERROR',
                    'status_code': None,
                    'request_body': '',
                    'response_data': '',
                    'error_message': (
                        '앞선 Discord 배치 요청이 실패하여 이 이벤트는 전송되지 않았습니다.'
                    ),
                    'elapsed_ms': 0,
                }
            break

        if offset + len(chunk) < len(embed_entries):
            if rate_limit_error is not None:
                wait_seconds = 0.0
            else:
                wait_seconds = get_discord_wait_seconds(
                    int(destination_dict.get('id') or 0) or None,
                )
            if rate_limit_error is not None:
                unattempted_indices = {
                    event_index
                    for event_index, _, _ in embed_entries[offset + len(chunk):]
                }
                for event_index in unattempted_indices:
                    results[event_index] = {
                        'status': 'NETWORK_ERROR',
                        'status_code': None,
                        'request_method': 'POST',
                        'request_url': mask_sensitive_url(first_rendered['url']),
                        'request_headers': '{}',
                        'request_body': '',
                        'response_data': '',
                        'error_message': 'Discord Rate Limit 상태를 갱신하지 못해 후속 청크를 전송하지 않았습니다.',
                        'elapsed_ms': 0,
                    }
                break
            if wait_seconds > 0:
                remaining_deadline = get_dispatch_deadline_remaining()
                if (
                    remaining_deadline is not None
                    and wait_seconds >= remaining_deadline
                ):
                    unattempted_indices = {
                        event_index
                        for event_index, _, _ in embed_entries[offset + len(chunk):]
                    }
                    for event_index in unattempted_indices:
                        results[event_index] = {
                            'status': 'TIMEOUT',
                            'status_code': None,
                            'request_method': 'POST',
                            'request_url': mask_sensitive_url(first_rendered['url']),
                            'request_headers': '{}',
                            'request_body': '',
                            'response_data': '',
                            'error_message': (
                                'Discord Rate Limit 대기 시간이 Destination 전체 실행 제한 시간을 초과합니다.'
                            ),
                            'elapsed_ms': 0,
                        }
                    break
                time.sleep(wait_seconds)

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
                'Discord retry delay fallback selected: %s '
                'source=exponential_backoff retry_count=%s wait=%.3fs',
                log_data.get('_dispatch_log_context')
                or f'destination_id={destination_id}',
                retry_count,
                wait_seconds,
            )
        apply_discord_rate_limit(destination_id, log_data)

    def get_retry_wait_stage(self, decision: Any) -> str:
        return self.worker_queue_stage
