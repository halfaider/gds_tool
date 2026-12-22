"""Destination HTTP 요청 템플릿 렌더링 및 컨텍스트 구성."""

import json
import ntpath
from typing import Any
from urllib.parse import quote, quote_plus

from jinja2.sandbox import SandboxedEnvironment

from ..domain.paths import get_path_module
from ..utils import strip_wrapping_quotes
from .conditions import ConditionEvaluator
from .url import validate_destination_url


def _filter_urlencode(value: Any) -> str:
    """Jinja 템플릿 값을 URL 쿼리 인코딩 문자열로 변환한다."""
    return quote_plus(str('' if value is None else value))


def _filter_quote(value: Any) -> str:
    """Jinja 템플릿 값을 URL 경로용 인코딩 문자열로 변환한다."""
    return quote(str('' if value is None else value), safe='')


def _filter_tojson(value: Any) -> str:
    """Jinja 템플릿 값을 유니코드 JSON 문자열로 직렬화한다."""
    return json.dumps(value, ensure_ascii=False)


def validate_dispatch_path(path: Any, *, allow_empty: bool = False) -> str:
    """배포 경로의 모호하거나 상위 디렉터리를 벗어나는 요소를 거부한다."""
    value = str(path or '')
    if not value.strip():
        if allow_empty:
            return ''
        raise ValueError('배포 경로가 비어 있습니다.')
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError('배포 경로에 제어 문자를 사용할 수 없습니다.')

    normalized = value.replace('\\', '/')
    drive, tail = ntpath.splitdrive(value)
    if drive and not drive.startswith(('\\\\', '//')) and not tail.startswith(('/', '\\')):
        raise ValueError('드라이브 기준점이 없는 경로는 사용할 수 없습니다.')
    if any(part in ('.', '..') for part in normalized.split('/')):
        raise ValueError('배포 경로에 . 또는 .. 경로 요소를 사용할 수 없습니다.')
    return value


def validate_path_rules(
    path_rules: Any,
) -> list[dict[str, str]]:
    """경로 치환 규칙을 검증하고 표준 구조로 반환한다."""
    if path_rules is None:
        return []
    if not isinstance(path_rules, list) or len(path_rules) > 100:
        raise ValueError('경로 치환 규칙 형식이 올바르지 않습니다.')

    normalized_rules = []
    for rule in path_rules:
        if not isinstance(rule, dict):
            raise ValueError('경로 치환 규칙 형식이 올바르지 않습니다.')  # noqa: TRY004 - 경로 검증 오류는 ValueError로 통일한다.
        source = rule.get('from', '')
        target = rule.get('to', '')

        if not isinstance(source, str) or not isinstance(target, str):
            raise ValueError('경로 치환 규칙은 문자열 경로만 사용할 수 있습니다.')  # noqa: TRY004 - 경로 검증 오류는 ValueError로 통일한다.
        source = source.strip()
        target = target.strip()
        if not source:
            raise ValueError('경로 치환 원본을 입력하세요.')
        validate_dispatch_path(source)
        validate_dispatch_path(target, allow_empty=True)

        source_normalized = source.replace('\\', '/').rstrip('/')
        source_drive, source_tail = ntpath.splitdrive(source)
        is_windows_drive_root = (
            bool(source_drive)
            and not source_drive.startswith(('\\\\', '//'))
            and not source_tail.strip('/\\')
        )
        if not source_normalized or is_windows_drive_root:
            raise ValueError('경로 치환 원본을 루트 경로 하나로 설정할 수 없습니다.')
        normalized_rules.append({'from': source, 'to': target})
    return normalized_rules


def _filter_replace_win(value: Any) -> str:
    """경로 구분자를 Windows 형식으로 바꾼다."""
    return str(value or '').replace('/', '\\')


class TemplateRenderer:
    """Jinja2 SandboxedEnvironment 기반 Destination 요청 렌더러."""

    def __init__(self) -> None:
        """안전한 Jinja 환경과 사용자 정의 필터를 초기화한다."""
        self.env = SandboxedEnvironment(autoescape=False)
        self.env.filters['urlencode'] = _filter_urlencode
        self.env.filters['quote'] = _filter_quote
        self.env.filters['tojson'] = _filter_tojson
        self.env.filters['replace_win'] = _filter_replace_win

    @staticmethod
    def apply_path_rules(
        gds_path: str | None, path_rules: list[dict[str, str]] | None = None,
    ) -> str:
        """경로 구성 요소 경계를 지키며 등록된 경로 접두사를 순서대로 치환한다."""
        rules = validate_path_rules(path_rules)
        ret = validate_dispatch_path(gds_path, allow_empty=True)
        if not ret:
            return ret

        for rule in rules:
            src = rule['from'].replace('\\', '/').rstrip('/')
            dst = rule['to']
            normalized_path = ret.replace('\\', '/')
            normalized_source = src

            # 절대 경로 규칙은 절대 경로에만 적용하고, 상대 규칙은
            # GDS 경로의 선행 슬래시를 제외한 경로 접두사와 비교한다.
            compare_path = normalized_path
            if not normalized_source.startswith('/') and compare_path.startswith('/'):
                compare_path = compare_path[1:]
            if (
                compare_path != normalized_source
                and not compare_path.startswith(normalized_source + '/')
            ):
                continue

            suffix = compare_path[len(normalized_source):]
            if not suffix:
                ret = dst
            elif not dst:
                ret = suffix
            else:
                separator = '\\' if '\\' in dst and '/' not in dst else '/'
                base = dst.rstrip('/\\')
                if not base:
                    ret = separator + suffix.lstrip('/').replace('/', separator)
                else:
                    ret = base + separator + suffix.lstrip('/').replace('/', separator)
            ret = validate_dispatch_path(ret, allow_empty=True)
        return ret

    @staticmethod
    def build_context(
        item_dict: dict[str, Any], raw_data: dict[str, Any] | None = None,
        local_path: str | None = None,
    ) -> dict[str, Any]:
        """템플릿 렌더링에 필요한 이벤트·경로 컨텍스트를 구성한다."""
        item_dict = item_dict or {}
        raw = raw_data if isinstance(raw_data, dict) else item_dict.get('data')
        if not isinstance(raw, dict):
            raw = {}

        fields = ConditionEvaluator.extract_context_fields(item_dict, raw)
        gds_path = fields['gds_path']
        resolved_local = local_path if local_path is not None else (item_dict.get('local_path') or gds_path)
        resolved_local = validate_dispatch_path(resolved_local, allow_empty=True)

        path_module = get_path_module(resolved_local)
        dirname = path_module.dirname(resolved_local) if resolved_local else ''
        basename = path_module.basename(resolved_local) if resolved_local else ''
        filename, ext = path_module.splitext(basename)

        item_ctx = dict(item_dict)
        item_ctx.pop('_dispatch_is_batch', None)
        item_ctx['local_path'] = resolved_local

        return {
            'item': item_ctx,
            'gds_path': gds_path,
            'local_path': resolved_local,
            'mode': fields['mode'],
            'scan_mode': fields['scan_mode'],
            'channel': fields['channel'],
            'user': fields['user'],
            'dirname': dirname,
            'basename': basename,
            'filename': filename,
            'ext': ext,
            'raw': raw,
        }

    def render_text(self, template_str: str, context: dict[str, Any]) -> str:
        """주어진 컨텍스트로 단일 Jinja 템플릿을 렌더링한다."""
        if not template_str:
            return ''
        tmpl = self.env.from_string(str(template_str))
        return tmpl.render(**context)

    @staticmethod
    def parse_kv_or_json(rendered_text: str) -> dict[str, str]:
        """JSON 또는 줄 단위 key-value 문자열을 딕셔너리로 파싱한다."""
        text = (rendered_text or '').strip()
        if not text:
            return {}

        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return {
                    strip_wrapping_quotes(key): str(value)
                    for key, value in parsed.items()
                }
        except (ValueError, TypeError):
            pass

        result = {}
        for line in text.splitlines():
            line = line.strip().rstrip(',').strip()
            if not line or line in ('{', '}') or line.startswith('#'):
                continue
            separators = [pos for pos in (line.find(':'), line.find('=')) if pos >= 0]
            if not separators:
                continue
            separator_pos = min(separators)
            key = strip_wrapping_quotes(line[:separator_pos])
            value = line[separator_pos + 1:].strip().rstrip(',').strip()
            value = strip_wrapping_quotes(value)
            if key:
                result[key] = value
        return result

    def render_request(
        self, destination_dict: dict[str, Any], item_dict: dict[str, Any],
        raw_data: dict[str, Any] | None = None,
        batch_events: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Destination 설정과 이벤트 데이터로 실제 HTTP 요청 정보를 만든다."""
        gds_path = (item_dict or {}).get('gds_path') or ''
        local_path = self.apply_path_rules(
            gds_path,
            path_rules=destination_dict.get('path_rules'),
        )
        ctx = self.build_context(item_dict, raw_data=raw_data, local_path=local_path)
        if batch_events is not None:
            ctx['events'] = batch_events
        else:
            ctx['events'] = [{
                'item': ctx['item'],
                'raw': ctx['raw'],
                'gds_path': ctx['gds_path'],
                'scan_mode': ctx['scan_mode'],
                'local_path': ctx['local_path'],
            }]
        ctx['event_count'] = len(ctx['events'])

        method = (destination_dict.get('method') or 'POST').upper().strip()
        if method not in ('GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD'):
            raise ValueError(f'지원하지 않는 HTTP 메서드입니다: {method}')
        url = validate_destination_url(
            self.render_text(destination_dict.get('url_template') or '', ctx),
        )
        headers_raw = self.render_text(destination_dict.get('headers_template') or '', ctx)
        params_raw = self.render_text(destination_dict.get('params_template') or '', ctx)
        body_type = (destination_dict.get('body_type') or 'none').lower().strip()
        if body_type not in ('none', 'json', 'form', 'raw'):
            raise ValueError(f'지원하지 않는 Body 형식입니다: {body_type}')
        body_raw = self.render_text(destination_dict.get('body_template') or '', ctx)

        headers = self.parse_kv_or_json(headers_raw)
        params = self.parse_kv_or_json(params_raw)

        return {
            'method': method,
            'url': url,
            'headers': headers,
            'params': params,
            'body_type': body_type,
            'body': body_raw,
            'local_path': ctx['local_path'],
        }
