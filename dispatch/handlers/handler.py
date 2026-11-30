"""Dispatch 명령의 외부 진입점과 공용 응답 직렬화를 제공한다."""

from typing import Any

from ...setup import F
from ..persistence.models import ModelFPDestination, ModelFPDispatchGroup
from .history import DispatchHistoryHandlerMixin
from .retry import DispatchRetryHandlerMixin
from .settings import DispatchSettingsHandlerMixin
from .testing import DispatchTestingHandlerMixin
from ..config.presets import get_destination_presets
from ..destinations.config import get_destination_ui_options
from ..transport.http import mask_sensitive_template, mask_sensitive_url


class FPDispatchHandler(
    DispatchTestingHandlerMixin,
    DispatchHistoryHandlerMixin,
    DispatchRetryHandlerMixin,
    DispatchSettingsHandlerMixin,
):
    """명령을 기능별 핸들러에 위임하는 공개 진입점."""

    _COMMAND_HANDLERS: dict[str, str] = {
        'dispatch_list': '_handle_dispatch_list',
        'group_save': '_handle_group_save',
        'group_toggle': '_handle_group_toggle',
        'group_delete': '_handle_group_delete',
        'dispatch_save': '_handle_dispatch_save',
        'dispatch_reorder': '_handle_dispatch_reorder',
        'dispatch_toggle': '_handle_dispatch_toggle',
        'dispatch_delete': '_handle_dispatch_delete',
        'dispatch_test_single': '_handle_dispatch_test_single',
        'dispatch_inject_state': '_handle_dispatch_inject_state',
        'dispatch_inject': '_handle_dispatch_inject',
        'dispatch_log_state': '_handle_dispatch_log_state',
        'dispatch_log_list': '_handle_dispatch_log_list',
        'dispatch_event_detail': '_handle_dispatch_event_detail',
        'dispatch_event_retry': '_handle_dispatch_event_retry',
        'dispatch_event_action_retry': '_handle_dispatch_event_action_retry',
        'dispatch_log_retry': '_handle_dispatch_log_retry',
    }

    @staticmethod
    def _sanitize_server_config(value: Any) -> Any:
        """API 응답에서 인증 비밀값을 제거하고 설정 여부만 남긴다."""
        if isinstance(value, dict):
            result = {}
            secret_keys = {
                'password', 'token', 'secret', 'api_key', 'client_secret',
                'access_key', 'private_key', 'webhook_token',
            }
            for key, item in value.items():
                if str(key).lower() in secret_keys:
                    result[f'{key}_configured'] = bool(item)
                else:
                    result[key] = FPDispatchHandler._sanitize_server_config(item)
            return result
        if isinstance(value, list):
            return [
                FPDispatchHandler._sanitize_server_config(item)
                for item in value
            ]
        return value

    @staticmethod
    def _serialize_destination(item: ModelFPDestination) -> dict[str, Any]:
        """Destination 모델을 인증 정보가 제거된 응답 데이터로 변환한다."""
        data = item.as_dict()
        server_config = data.get('server_config')
        if isinstance(server_config, dict):
            server_config = FPDispatchHandler._sanitize_server_config(
                server_config,
            )
            connection = server_config.get('connection')
            if isinstance(connection, dict) and connection.get('url'):
                connection['url'] = mask_sensitive_url(connection['url'])
            request_settings = server_config.get('request_settings')
            if isinstance(request_settings, dict):
                for field in (
                    'headers_template', 'params_template', 'body_template',
                ):
                    if request_settings.get(field):
                        request_settings[field] = mask_sensitive_template(
                            request_settings[field],
                        )
            data['server_config'] = server_config

        if data.get('url_template'):
            data['url_template'] = mask_sensitive_url(data['url_template'])
        for field in (
            'headers_template', 'params_template', 'body_template',
        ):
            if data.get(field):
                data[field] = mask_sensitive_template(data[field])
        return data

    @staticmethod
    def handle_command(
        command: str, arg1: Any, arg2: Any, arg3: Any, req: Any,
    ) -> dict[str, Any] | None:
        """명령 이름에 대응하는 처리 메소드를 찾아 실행한다."""
        method_name = FPDispatchHandler._COMMAND_HANDLERS.get(command)
        if method_name is None:
            return None
        handler = getattr(FPDispatchHandler, method_name)
        return handler(arg1, arg2, arg3)

    @staticmethod
    def _handle_dispatch_list(
        arg1: Any = None, arg2: Any = None, arg3: Any = None,
    ) -> dict[str, Any] | None:
        """Destination 그룹과 단계 목록을 조회한다."""
        with F.app.app_context():
            groups_data = []
            all_destinations = []
            for group_item in ModelFPDispatchGroup.get_all():
                group_data = group_item.as_dict()
                group_data['destinations'] = [
                    FPDispatchHandler._serialize_destination(item)
                    for item in ModelFPDestination.get_by_group(group_item.id)
                ]
                all_destinations.extend(group_data['destinations'])
                groups_data.append(group_data)

        presets = get_destination_presets()
        preset_options = get_destination_ui_options(presets)
        return {
            'ret': 'success',
            'groups': groups_data,
            'data': all_destinations,
            'presets': presets,
            'preset_options': preset_options,
        }
