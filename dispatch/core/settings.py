"""Dispatch 전역 실행 설정을 조회한다."""

from ..policies.rate_limit import get_max_retries
from ...setup import P


def get_default_timeout() -> int:
    """전역 Dispatch 요청 타임아웃을 초 단위로 반환한다."""
    # ModelSetting.get_int는 DB 조회·변환 오류를 자체 로그에 남기고 None을 반환한다.
    # 설정값이 없거나 0이면 기존 기본 타임아웃을 사용한다.
    configured_timeout = P.ModelSetting.get_int('fp_dispatch_default_timeout')
    return configured_timeout or 10


def get_dispatch_max_retries() -> int:
    """설정값을 반영한 Dispatch 최대 재시도 횟수를 반환한다."""
    configured_retries = P.ModelSetting.get_int('fp_dispatch_max_retries')
    return get_max_retries(configured_retries)
