"""Destination 전용 작업 대기열이 사용하는 공통 정책 자료형."""

from dataclasses import dataclass

DISPATCH_LEASE_SECONDS = 300


@dataclass(frozen=True)
class DispatchQueuePolicy:
    """공용 DB 큐에 전달하는 전용 대기열의 선점 및 배치 정책."""

    pending_stage: str
    running_stage: str
    max_batch_size: int | None = None


__all__ = ['DISPATCH_LEASE_SECONDS', 'DispatchQueuePolicy']
