"""Destination 요청 단계의 요청값 조립과 제한 적용."""

import json
from typing import Any

from ..config.template import TemplateRenderer
from ..destinations.config import get_destination_config
from ..utils import strip_wrapping_quotes


def _render_mapping_template(
    renderer: TemplateRenderer, template: Any, context: dict[str, Any],
    field_label: str,
) -> dict[str, Any]:
    """템플릿을 렌더링하고 JSON 또는 키-값 형식으로 해석한다."""
    rendered = renderer.render_text(str(template or ''), context).strip()
    if not rendered:
        return {}
    parsed = renderer.parse_kv_or_json(rendered)
    if not parsed and rendered not in ('{}', ''):
        raise ValueError(f'{field_label} 형식이 올바르지 않습니다.')
    return parsed


def _clean_mapping_key(key: Any) -> str:
    """요청에 사용할 필드 이름에서 공백과 바깥 따옴표를 제거한다."""
    normalized = strip_wrapping_quotes(key)
    if not normalized:
        raise ValueError('요청 필드 이름이 비어 있습니다.')
    return normalized


def _normalize_mapping_key(key: Any) -> str:
    """정규화한 요청 필드 이름을 대소문자 구분 없이 비교한다."""
    return _clean_mapping_key(key).casefold()


def _merge_mapping(
    base: dict[str, Any], additions: dict[str, Any],
    protected_keys: set[str],
) -> dict[str, Any]:
    """필수 기본 키를 보호하면서 중복된 사용자 지정 키를 병합한다."""
    protected = {_normalize_mapping_key(key) for key in protected_keys}
    result: dict[str, Any] = {}

    for key, value in (base or {}).items():
        clean_key = _clean_mapping_key(key)
        normalized_key = _normalize_mapping_key(clean_key)
        for existing_key in list(result):
            if _normalize_mapping_key(existing_key) == normalized_key:
                result.pop(existing_key)
        result[clean_key] = value

    for key, value in (additions or {}).items():
        clean_key = _clean_mapping_key(key)
        normalized_key = _normalize_mapping_key(clean_key)
        if normalized_key in protected:
            continue
        for existing_key in list(result):
            if _normalize_mapping_key(existing_key) == normalized_key:
                result.pop(existing_key)
        result[clean_key] = value
    return result


def prepare_step_request(
    destination: dict[str, Any],
    step_name: str,
    item: dict[str, Any],
    raw: dict[str, Any],
    *,
    headers: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    body: Any = None,
    timeout: int = 10,
    verify_ssl: bool = True,
    protected_headers: tuple[str, ...] = (),
    protected_params: tuple[str, ...] = (),
    protected_body_fields: tuple[str, ...] = (),
    batch_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """요청 단계에 허용된 설정만 기본 요청값에 반영한다."""
    preset_key = str(destination.get('preset_key') or '').lower()
    dispatcher_type = str(
        destination.get('_dispatch_type') or preset_key or 'http'
    ).lower()
    destination_config = get_destination_config(dispatcher_type)
    if step_name not in destination_config.request_steps:
        raise ValueError(
            f'지원하지 않는 요청 단계입니다: {dispatcher_type}.{step_name}'
        )

    server_config = destination.get('server_config')
    if server_config is None:
        server_config = {}
    if not isinstance(server_config, dict):
        raise ValueError('Destination 설정 형식이 올바르지 않습니다.')  # noqa: TRY004 - 설정 검증 오류는 ValueError로 통일한다.

    request_settings = destination_config.normalize_request_settings(
        server_config.get('request_settings'),
    )
    # 프로필에는 공통 입력값을 모두 보존하고, 각 요청 단계에서 허용된 값만 적용한다.
    allowed_fields = destination_config.request_steps[step_name]
    override = {
        field: value
        for field, value in request_settings.items()
        if field in allowed_fields
    }

    renderer = TemplateRenderer()
    item_data = dict(item or {})
    raw_data = raw if isinstance(raw, dict) else {}
    local_path = renderer.apply_path_rules(
        item_data.get('gds_path') or '',
        path_rules=destination.get('path_rules'),
    )
    context = renderer.build_context(
        item_data, raw_data=raw_data, local_path=local_path,
    )
    if batch_events is None:
        context['events'] = [{
            'item': context['item'],
            'raw': context['raw'],
            'gds_path': context['gds_path'],
            'scan_mode': context['scan_mode'],
            'local_path': context['local_path'],
        }]
    else:
        rendered_events = []
        for event in batch_events:
            event_item = event.get('item_data') or event.get('item') or {}
            event_raw = event.get('raw_data') or event.get('raw') or {}
            event_path = event.get('local_path')
            if event_path is None:
                event_path = renderer.apply_path_rules(
                    event_item.get('gds_path') or '',
                    path_rules=destination.get('path_rules'),
                )
            event_context = renderer.build_context(
                event_item, raw_data=event_raw, local_path=event_path,
            )
            rendered_events.append({
                'item': event_context['item'],
                'raw': event_context['raw'],
                'gds_path': event_context['gds_path'],
                'scan_mode': event_context['scan_mode'],
                'local_path': event_context['local_path'],
            })
        context['events'] = rendered_events
    context['event_count'] = len(context['events'])

    extra_headers = _render_mapping_template(
        renderer, override.get('headers_template'), context,
        f'{step_name} Headers',
    )
    extra_params = _render_mapping_template(
        renderer, override.get('params_template'), context,
        f'{step_name} Query Params',
    )
    merged_headers = _merge_mapping(
        headers or {}, extra_headers, set(protected_headers),
    )
    merged_params = _merge_mapping(
        params or {}, extra_params, set(protected_params),
    )

    merged_body = dict(body) if isinstance(body, dict) else body
    body_template = str(override.get('body_template') or '').strip()
    if body_template:
        rendered_body = renderer.render_text(body_template, context)
        try:
            extra_body = json.loads(rendered_body)
        except (TypeError, ValueError) as exc:
            raise ValueError(f'{step_name} 추가 JSON Body 형식이 올바르지 않습니다: {exc}') from exc
        if not isinstance(extra_body, dict):
            raise ValueError(f'{step_name} 추가 JSON Body는 객체 형식이어야 합니다.')
        if merged_body is None:
            merged_body = {}
        if not isinstance(merged_body, dict):
            raise ValueError(f'{step_name}의 기본 Body가 JSON 객체가 아닙니다.')
        protected_body = {str(key).lower() for key in protected_body_fields}
        for key, value in extra_body.items():
            if str(key).lower() not in protected_body:
                merged_body[key] = value

    resolved_timeout = timeout
    resolved_verify_ssl = verify_ssl

    return {
        'headers': merged_headers,
        'params': merged_params,
        'body': merged_body,
        'timeout': max(1, min(300, int(resolved_timeout or 10))),
        'verify_ssl': bool(resolved_verify_ssl),
    }
