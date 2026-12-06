"""실행 동작의 순서와 실행 계획 구성 유틸리티."""

from typing import Any


def snapshot_destination_orders(
    destinations: list[dict[str, Any]],
) -> dict[str, int]:
    """작업 접수 시 Destination별 실행 순서를 JSON 직렬화 가능한 형태로 보존한다."""
    orders = {}
    for index, destination in enumerate(destinations):
        destination_id = int(destination['id'])
        raw_order = destination.get('sort_order')
        orders[str(destination_id)] = (
            int(raw_order) if raw_order is not None else index
        )
    return orders


def build_destination_plan(
    destinations: list[dict[str, Any]],
    destination_orders: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """같은 실행 순서의 동작을 하나의 실행 계획 묶음으로 구성한다."""
    order_snapshot = destination_orders or {}
    grouped = {}
    for index, destination in enumerate(destinations):
        destination_id = int(destination['id'])
        raw_order = order_snapshot.get(
            str(destination_id),
            destination.get('sort_order', index),
        )
        order = int(raw_order) if raw_order is not None else index
        grouped.setdefault(order, []).append(destination)

    return [
        {'order': order, 'destinations': grouped[order]}
        for order in sorted(grouped)
    ]


def get_plan_start_order(
    plan: list[dict[str, Any]],
    destination_id: int | None,
) -> int | None:
    """재개할 동작이 포함된 실행 계획 순서 번호를 반환한다."""
    if destination_id is None:
        return None
    for plan_group in plan:
        if any(
            int(destination['id']) == int(destination_id)
            for destination in plan_group['destinations']
        ):
            return int(plan_group['order'])
    raise ValueError(
        f'재개할 Destination을 실행 계획에서 찾을 수 없습니다: destination_id={destination_id}'
    )


def filter_destinations_from_order(
    destinations: list[dict[str, Any]],
    start_destination_id: int,
) -> list[dict[str, Any]]:
    """선택한 동작과 같은 순서의 병렬 동작 및 후속 순서의 동작을 반환한다."""
    selected_order = None
    normalized_orders = {}
    for index, destination in enumerate(destinations):
        destination_id = int(destination['id'])
        raw_order = destination.get('sort_order')
        order = int(raw_order) if raw_order is not None else index
        normalized_orders[destination_id] = order
        if destination_id == int(start_destination_id):
            selected_order = order

    if selected_order is None:
        raise ValueError(
            '재실행할 Destination이 그룹 실행 계획에 없습니다: '
            f'destination_id={start_destination_id}'
        )

    return [
        destination
        for destination in destinations
        if (
            normalized_orders[int(destination['id'])] >= selected_order
            and (
                int(destination['id']) == int(start_destination_id)
                or destination.get('enabled')
            )
        )
    ]


def filter_plan_from_order(
    plan: list[dict[str, Any]],
    start_order: int | None,
) -> list[dict[str, Any]]:
    """지정한 실행 순서와 그 이후 순서로 실행 계획을 제한한다."""
    if start_order is None:
        return plan
    return [
        plan_group for plan_group in plan
        if int(plan_group['order']) >= int(start_order)
    ]
