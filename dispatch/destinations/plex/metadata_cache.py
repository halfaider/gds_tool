"""Plex ratingKey 조회 결과를 공용 Dispatch 캐시에 보관하는 어댑터."""

import math
import time
from typing import Any, Callable

from ...cache import DispatchCache, get_dispatch_cache
from .metadata_resolver import TYPE_CODES


CACHE_TTL_SECONDS = 24 * 60 * 60
CACHE_KEY_PREFIX = 'plex:metadata:'


class PlexMetadataCache:
    """Plex 메타데이터 대상 검증과 공용 캐시를 연결한다."""

    def __init__(
        self,
        cache: DispatchCache,
        ttl_seconds: int = CACHE_TTL_SECONDS,
    ) -> None:
        self.cache = cache
        self.ttl_seconds = max(1, int(ttl_seconds))

    def _make_cache_key(self, key: str) -> str:
        """Dispatch 공용 캐시 안에서 Plex 메타데이터 키를 구분한다."""
        return f'{CACHE_KEY_PREFIX}{key}'

    def _is_valid_payload(self, payload: Any) -> bool:
        """Plex 검색 결과 캐시에 필수 식별 정보와 유효한 생성 시각이 있는지 확인한다."""
        if (
            not isinstance(payload, dict)
            or not payload.get('rating_key')
            or str(payload.get('target_type') or '').casefold() not in TYPE_CODES
            or not payload.get('section_id')
        ):
            return False

        cached_at = payload.get('cached_at')
        if cached_at is None:
            return True
        try:
            age = time.time() - float(cached_at)
        except (TypeError, ValueError, OverflowError):
            return False
        return math.isfinite(age) and 0 <= age < self.ttl_seconds

    def _resolve_validated(
        self, resolver: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        """Resolver 결과가 유효한 Plex 대상인지 확인한 뒤 반환한다."""
        resolved = resolver()
        if not self._is_valid_payload(resolved):
            raise ValueError('ratingKey와 대상 유형이 없는 값은 캐시할 수 없습니다.')
        return dict(resolved)

    def get(self, key: str) -> dict[str, Any] | None:
        """TTL이 유효하고 필수 식별 정보가 있는 Plex 대상을 반환한다."""
        cache_key = self._make_cache_key(key)
        with self.cache.lock(cache_key):
            payload = self.cache.get(cache_key)
            if payload is None:
                return None
            if not self._is_valid_payload(payload):
                self.cache.delete(cache_key)
                return None
            return dict(payload)

    def set(self, key: str, value: dict[str, Any]) -> None:
        """Plex 대상 정보를 공용 캐시에 기본 TTL로 저장한다."""
        if not self._is_valid_payload(value):
            raise ValueError(
                'Plex 캐시 값에는 유효한 ratingKey, 대상 유형, 라이브러리 ID가 필요합니다.'
            )
        self.cache.set(
            self._make_cache_key(key),
            dict(value),
            ttl_seconds=self.ttl_seconds,
        )

    def get_or_resolve(
        self,
        key: str,
        resolver: Callable[[], dict[str, Any]],
    ) -> tuple[dict[str, Any], bool]:
        """동일 키 검색을 합치고 캐시 적중 여부와 대상을 반환한다."""
        return self.cache.get_or_resolve(
            self._make_cache_key(key),
            lambda: self._resolve_validated(resolver),
            ttl_seconds=self.ttl_seconds,
            validator=self._is_valid_payload,
        )

    def invalidate(self, key: str) -> None:
        """삭제되었거나 잘못된 ratingKey 캐시 항목을 제거한다."""
        self.cache.delete(self._make_cache_key(key))

    def invalidate_if_matches(self, key: str, rating_key: str) -> bool:
        """현재 캐시의 ratingKey가 실패한 값과 같을 때만 무효화한다."""
        return self.cache.delete_if(
            self._make_cache_key(key),
            lambda payload: (
                isinstance(payload, dict)
                and str(payload.get('rating_key') or '') == str(rating_key)
            ),
        )

    def resolve_fresh(
        self,
        key: str,
        resolver: Callable[[], dict[str, Any]],
        stale_rating_key: str,
    ) -> dict[str, Any]:
        """다른 Worker가 이미 갱신했다면 새 ratingKey를 재사용하고, 아니면 재검색한다."""
        resolved, _cache_hit = self.cache.get_or_resolve(
            self._make_cache_key(key),
            lambda: self._resolve_validated(resolver),
            ttl_seconds=self.ttl_seconds,
            validator=lambda payload: (
                self._is_valid_payload(payload)
                and str(payload.get('rating_key') or '') != str(stale_rating_key)
            ),
        )
        return dict(resolved)


def get_plex_metadata_cache() -> PlexMetadataCache:
    """공용 Dispatch 캐시를 사용하는 가벼운 Plex 어댑터를 반환한다."""
    return PlexMetadataCache(get_dispatch_cache())
