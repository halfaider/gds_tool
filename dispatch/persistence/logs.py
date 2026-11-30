"""Dispatch 실행 로그의 DB 저장."""

from typing import Any

from ...setup import F, db
from .models import ModelFPDispatchLog


def _build_dispatch_log(log_data: dict[str, Any]) -> ModelFPDispatchLog:
    """로그 payload를 DB 모델로 변환한다."""
    log_item = ModelFPDispatchLog()
    log_item.fp_item_id = log_data.get('fp_item_id')
    log_item.job_id = log_data.get('job_id')
    context_data = log_data.get('context_data')
    if log_data.get('fp_item_id') is not None:
        # 저장된 GDS 이벤트는 fp_item에서 다시 읽을 수 있어 로컬 경로만 남긴다.
        local_path = log_data.get('local_path')
        context_data = {'local_path': local_path} if local_path else None
    elif isinstance(context_data, dict) and log_data.get('local_path'):
        # DB 이벤트가 없는 수동 실행은 재실행에 필요한 컨텍스트를 보존한다.
        context_data = dict(context_data)
        context_data['local_path'] = log_data['local_path']
    log_item.context_data = context_data
    log_item.destination_id = log_data.get('destination_id')
    log_item.destination_name = log_data.get('destination_name')
    log_item.status = log_data.get('status')
    log_item.status_code = log_data.get('status_code')
    log_item.request_method = log_data.get('request_method')
    log_item.request_url = log_data.get('request_url')
    if log_item.status == 'SUCCESS':
        # 성공 로그에는 요청·응답 상세를 저장하지 않는다.
        log_item.request_headers = None
        log_item.request_body = None
        log_item.response_data = None
    else:
        # 실패 로그는 원인 분석을 위해 요청·응답 상세를 보존한다.
        log_item.request_headers = log_data.get('request_headers')
        log_item.request_body = log_data.get('request_body')
        log_item.response_data = log_data.get('response_data')
    log_item.error_message = log_data.get('error_message')
    log_item.elapsed_ms = log_data.get('elapsed_ms')
    return log_item


def save_dispatch_log_in_transaction(log_data: dict[str, Any]) -> int:
    """현재 DB 트랜잭션 안에 로그를 추가하고 flush 후 ID를 반환한다."""
    log_item = _build_dispatch_log(log_data)
    db.session.add(log_item)
    db.session.flush()
    return int(log_item.id)


def save_dispatch_log(log_data: dict[str, Any]) -> int:
    """Destination 실행 결과를 이력 테이블에 저장하고 ID를 반환한다."""
    with F.app.app_context():
        log_item = _build_dispatch_log(log_data)
        log_item.save()
        log_id = log_item.id
    return log_id
