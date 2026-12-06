from typing import Any

from flask import render_template

from .setup import P, PluginPageBase, jsonify
from plugin.route import default_route_socketio_page
from .model import ModelFPItem
from .dispatch.handlers.handler import FPDispatchHandler
from .dispatch.core.workers.general import start_dispatch_workers, stop_dispatch_workers


class PageFPDispatch(PluginPageBase):
    """GDS Dispatch 설정 및 실행 이력 페이지."""

    def __init__(self, P: Any, parent: Any) -> None:
        """Dispatch 설정 및 실행 이력 페이지의 기본값을 초기화한다."""
        super(PageFPDispatch, self).__init__(P, parent, name='dispatch')
        default_route_socketio_page(self)
        # Dispatch 설정은 새 네임스페이스를 사용한다.
        self.db_default = {
            'fp_use_dispatch': 'False',
            'fp_dispatch_default_timeout': '10',
            'fp_dispatch_max_retries': '5',
            'fp_dispatch_log_page': '1',
            'fp_dispatch_log_per_page': '10',
            'fp_dispatch_log_order': 'desc',
            'fp_dispatch_log_status': 'all',
            'fp_dispatch_log_mode': 'all',
            'fp_dispatch_log_scan_mode': 'all',
            'fp_dispatch_log_search': '',
            'fp_dispatch_inject_state': '{"form":{"channel":"bot_gds_user","mode":"USER","scan_mode":"ADD","gds_path":"/ROOT/GDRIVE/VIDEO/국내TV/드라마/테스트 (2026)/test.mkv","user":"test_admin","is_folder":false},"raw_json":"","save_item":true}',
        }

    def process_menu(self, req: Any) -> Any:
        """DB 마이그레이션 실패 시 Dispatch 화면 대신 차단 사유를 표시한다."""
        if not self.parent._migration_ready:
            return render_template(
                'gds_tool_fp_dispatch_unavailable.html',
                reason=self.parent._migration_error,
            ), 503
        return super().process_menu(req)

    def plugin_load(self) -> None:
        """DB 준비 상태를 확인한 후 이력 정리와 작업자를 시작한다."""
        if not self.parent._migration_ready:
            raise RuntimeError(
                f'Dispatch DB가 준비되지 않아 작업자를 시작할 수 없습니다: '
                f'{self.parent._migration_error}'
            )
        deleted_jobs, deleted_logs = ModelFPItem.cleanup_orphaned_dispatch_history()
        if deleted_jobs or deleted_logs:
            P.logger.info(
                'Cleaned orphaned destination history: jobs=%s logs=%s',
                deleted_jobs, deleted_logs,
            )
        start_dispatch_workers()

    def plugin_unload(self) -> None:
        """페이지 종료 시 Dispatch 작업자를 중지한다."""
        stop_dispatch_workers()

    def process_command(
        self, command: str, arg1: Any, arg2: Any, arg3: Any, req: Any,
    ) -> Any:
        """Dispatch 관리 명령을 처리한다."""
        if not self.parent._migration_ready:
            return jsonify({
                'ret': 'error',
                'msg': (
                    'Dispatch DB 초기화 실패로 요청을 차단했습니다: '
                    f'{self.parent._migration_error}'
                ),
            }), 503
        if command and (
            command.startswith(('dispatch_', 'group_', 'profile_'))
        ):
            try:
                result = FPDispatchHandler.handle_command(
                    command, arg1, arg2, arg3, req
                )
                if result is not None:
                    return jsonify(result)
                return jsonify({
                    'ret': 'error',
                    'msg': f'지원하지 않는 Dispatch 명령입니다: {command}',
                })
            except Exception:
                P.logger.exception('Command failed')
                return jsonify({
                    'ret': 'error',
                    'msg': 'Dispatch 명령 처리에 실패했습니다. 서버 로그를 확인하세요.',
                })
