"""GDS 변경 이벤트의 조건 평가."""

import re
from typing import Any


class ConditionEvaluator:
    """GDS 변경사항의 모드/경로/유저/채널 조건 및 AND/OR 조합 평가기."""

    SUPPORTED_FIELDS = ('mode', 'scan_mode', 'gds_path', 'channel', 'user')
    SUPPORTED_OPERATORS = (
        'eq', 'neq', 'in', 'not_in',
        'startswith', 'endswith', 'contains', 'not_contains', 'regex',
    )

    @staticmethod
    def extract_context_fields(
        item_dict: dict[str, Any], raw_data: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        """GDS 이벤트와 원본 Discord 데이터에서 조건 평가용 필드를 추출한다."""
        item_dict = item_dict or {}
        raw = raw_data if isinstance(raw_data, dict) else item_dict.get('data')
        if not isinstance(raw, dict):
            raw = {}

        msg_data = raw.get('msg') if isinstance(raw.get('msg'), dict) else {}
        inner_data = msg_data.get('data') if isinstance(msg_data.get('data'), dict) else {}

        user = (
            raw.get('user')
            or raw.get('author')
            or msg_data.get('user')
            or inner_data.get('user')
            or ''
        )
        channel = raw.get('ch') or raw.get('channel') or ''

        return {
            'mode': str(item_dict.get('mode') or ''),
            'scan_mode': str(item_dict.get('scan_mode') or ''),
            'gds_path': str(item_dict.get('gds_path') or ''),
            'channel': str(channel),
            'user': str(user),
        }

    @classmethod
    def evaluate_condition(
        cls, cond: dict[str, Any], ctx: dict[str, str],
    ) -> bool:
        """단일 조건식을 지정된 이벤트 컨텍스트에 대해 평가한다."""
        if not isinstance(cond, dict):
            return False
        field = (cond.get('field') or '').strip()
        operator = (cond.get('operator') or 'eq').strip()
        expected = '' if cond.get('value') is None else str(cond.get('value'))
        actual = '' if ctx.get(field) is None else str(ctx.get(field))

        if operator == 'eq':
            return actual == expected
        if operator == 'neq':
            return actual != expected
        if operator == 'in':
            candidates = [v.strip() for v in expected.split(',') if v.strip()]
            return actual in candidates
        if operator == 'not_in':
            candidates = [v.strip() for v in expected.split(',') if v.strip()]
            return actual not in candidates
        if operator == 'startswith':
            return actual.startswith(expected)
        if operator == 'endswith':
            return actual.endswith(expected)
        if operator == 'contains':
            return expected in actual
        if operator == 'not_contains':
            return expected not in actual
        if operator == 'regex':
            # 정규식 길이를 제한하고 일반적인 중첩 반복 패턴을 거부한다.
            if len(expected) > 256 or re.search(r'\([^)]*[+*{][^)]*\)[+*{]', expected):
                return False
            if re.search(r'(?:\.\*|\.\+){2,}', expected):
                return False
            try:
                return re.search(expected, actual) is not None
            except re.error:
                return False
        return False

    @classmethod
    def normalize_groups(
        cls, conditions: dict[str, Any],
    ) -> tuple[str | None, list[tuple[str, list[dict[str, Any]]]]]:
        """그룹 조건을 평가용 구조로 정규화한다."""
        if not isinstance(conditions, dict):
            return None, []

        raw_groups = conditions.get('groups')
        if not isinstance(raw_groups, list):
            return None, []

        group_logic = str(conditions.get('logic') or 'OR').upper()
        if group_logic not in ('AND', 'OR'):
            return None, []

        groups = []
        for group in raw_groups:
            if not isinstance(group, dict):
                return None, []
            items = group.get('conditions')
            logic = str(group.get('logic') or 'AND').upper()
            if logic not in ('AND', 'OR') or not isinstance(items, list) or not items:
                return None, []
            groups.append((logic, items))
        return group_logic, groups

    @classmethod
    def evaluate(
        cls, conditions: dict[str, Any], ctx: dict[str, str],
    ) -> bool:
        """그룹 내부 및 그룹 간 AND/OR 조건을 평가한다."""
        outer_logic, groups = cls.normalize_groups(conditions)
        if outer_logic is None:
            return False
        if not groups:
            return True
        results = []
        for inner_logic, group in groups:
            values = [cls.evaluate_condition(condition, ctx) for condition in group]
            results.append(any(values) if inner_logic == 'OR' else all(values))
        return all(results) if outer_logic == 'AND' else any(results)
