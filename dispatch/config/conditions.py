"""GDS 변경 이벤트의 조건 평가."""

import re
from typing import Any


def is_safe_regex_pattern(pattern: str) -> bool:
    """표준 re 엔진에서 과도한 백트래킹을 유발할 수 있는 패턴을 보수적으로 거부한다."""
    if len(pattern) > 256 or re.search(r'\\[1-9]|\\k[<{]|\(\?', pattern):
        return False

    groups: list[dict[str, bool]] = []
    in_character_class = False
    escaped = False
    quantifier_count = 0
    index = 0
    while index < len(pattern):
        character = pattern[index]
        if escaped:
            escaped = False
            index += 1
            continue
        if character == '\\':
            escaped = True
            index += 1
            continue
        if character == '[':
            in_character_class = True
            index += 1
            continue
        if character == ']' and in_character_class:
            in_character_class = False
            index += 1
            continue
        if in_character_class:
            index += 1
            continue
        if character == '(':
            groups.append({'quantifier': False, 'alternation': False})
        elif character == '|':
            if groups:
                groups[-1]['alternation'] = True
        elif character in '*+?':
            # lazy 수식자 '?'는 앞선 반복 연산자의 일부로 취급한다.
            if character == '?' and index > 0 and pattern[index - 1] in '*+?}':
                index += 1
                continue
            quantifier_count += 1
            if groups:
                groups[-1]['quantifier'] = True
        elif character == '{':
            close_index = pattern.find('}', index + 1)
            if close_index != -1 and pattern[index + 1:close_index].strip():
                quantifier_count += 1
                if groups:
                    groups[-1]['quantifier'] = True
                index = close_index
        elif character == ')':
            if not groups:
                return False
            group_state = groups.pop()
            next_character = pattern[index + 1:index + 2]
            group_is_repeated = next_character in ('*', '+', '?', '{')
            if group_is_repeated and (
                group_state['quantifier'] or group_state['alternation']
            ):
                return False
            if groups:
                groups[-1]['quantifier'] |= group_state['quantifier']
                groups[-1]['alternation'] |= group_state['alternation']
        if quantifier_count > 1:
            return False
        index += 1

    if groups or in_character_class or escaped:
        return False
    return not re.search(r'(?:\.\*|\.\+){2,}', pattern)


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
            return bool(expected) and expected in actual
        if operator == 'not_contains':
            return bool(expected) and expected not in actual
        if operator == 'regex':
            # 검색 대상 길이와 패턴 복잡도를 제한해 백트래킹 비용을 제한한다.
            if (
                not expected
                or len(actual) > 2048
                or not is_safe_regex_pattern(expected)
            ):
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
