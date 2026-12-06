"""Discord Destination의 HTTP 요청 단계를 선언한다."""

from ..base_config import BaseDestinationConfig


class DiscordConfig(BaseDestinationConfig):
    """Discord Webhook 요청은 단일 HTTP 단계로 처리한다."""
    operations = ({'value': 'send', 'label': '웹훅 전송'},)
    default_operation = 'send'
    request_steps = {'send': frozenset()}


__all__ = ['DiscordConfig']
