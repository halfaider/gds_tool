"""Discord Destination의 HTTP 요청 단계를 선언한다."""

from typing import Any

from ..base_config import BaseDestinationConfig


class DiscordConfig(BaseDestinationConfig):
    """Discord Webhook 요청은 단일 HTTP 단계로 처리한다."""
    request_steps = {'send': frozenset()}

    def normalize_settings(
        self,
        payload: dict[str, Any],
        previous_destination: dict[str, Any],
        preset: dict[str, Any],
        buffer_settings: dict[str, Any],
        request_settings: dict[str, Any],
        path_rules: list[dict[str, str]],
    ) -> dict[str, Any]:
        """Discord Webhook의 고정 요청 형식을 정규화한다."""
        normalized_payload = dict(payload)
        normalized_payload['method'] = 'POST'
        normalized_payload['body_type'] = 'json'
        server_config = normalized_payload.get('server_config')
        server_config = dict(server_config) if isinstance(server_config, dict) else {}
        normalized_payload['server_config'] = server_config

        normalized = super().normalize_settings(
            normalized_payload,
            previous_destination,
            preset,
            buffer_settings,
            request_settings,
            path_rules,
        )
        normalized['method'] = 'POST'
        normalized['body_type'] = 'json'
        return normalized


__all__ = ['DiscordConfig']
