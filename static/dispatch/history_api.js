// -----------------------------------------------------------------------------
// Dispatch History 서버 요청
// -----------------------------------------------------------------------------
(function(history, $) {
  'use strict';

  history.request = function(command, args, handlers) {
    args = args || [];
    handlers = handlers || {};

    return $.ajax({
      url: '/' + PACKAGE_NAME + '/ajax/' + MODULE_NAME + '/' + PAGE_NAME + '/command',
      type: 'POST',
      cache: false,
      data: {
        command: command,
        arg1: args.length > 0 ? args[0] : null,
        arg2: args.length > 1 ? args[1] : null,
        arg3: args.length > 2 ? args[2] : null
      },
      dataType: 'json',
      success: function(ret) {
        if (ret.msg != null) {
          var notificationLevel = ret.ret === 'error' ? 'danger' : ret.ret;
          notify(ret.msg, notificationLevel);
        }
        if (ret.modal != null) showModal(ret.modal, ret.title, false);
        if (ret.json != null) showModal(ret.json, ret.title, true);
        if (typeof handlers.success === 'function') handlers.success(ret);
      },
      error: function(xhr, status, error) {
        if (typeof handlers.error === 'function') {
          handlers.error(xhr, status, error);
        } else {
          notify('배포 실행 이력 요청에 실패했습니다. 서버 연결 상태를 확인하세요.', 'danger');
        }
      },
      complete: function(xhr, status) {
        if (typeof handlers.complete === 'function') handlers.complete(xhr, status);
      }
    });
  };
})(window.DispatchHistory, jQuery);
