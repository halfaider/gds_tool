// -----------------------------------------------------------------------------
// Dispatch History 실시간 갱신 조정
// -----------------------------------------------------------------------------
(function(history, $) {
  'use strict';

  var state = history.state;
  var refreshState = state.refresh;
  var refresh = {};

  function getIds(idMap) {
    return Object.keys(idMap);
  }

  function hasPendingWork() {
    return !!(
      refreshState.updateInProgress ||
      getIds(refreshState.pendingEventIds).length ||
      getIds(refreshState.pendingNewItemIds).length ||
      getIds(refreshState.pendingDetailIds).length ||
      getIds(refreshState.inFlightDetailIds).length
    );
  }

  function isUiBusy() {
    var selection = window.getSelection ? window.getSelection() : null;
    return $('.modal.show').length > 0 ||
      (selection && !selection.isCollapsed) ||
      Date.now() - refreshState.lastInteractionAt < 1200;
  }

  function updateStatus() {
    $('#dispatch_log_live_status').text(
      !hasPendingWork()
        ? ''
        : (refreshState.updateInProgress ? '실행 이력 갱신 중...' : '새 실행 상태 변경 감지')
    );
  }

  function refreshDetail(eventId) {
    var eventKey = String(eventId);
    if (!history.view.isDetailOpen(eventKey)) return;

    if (refreshState.inFlightDetailIds[eventKey]) {
      refreshState.pendingDetailIds[eventKey] = true;
      return;
    }
    refreshState.inFlightDetailIds[eventKey] = true;

    history.fetchDetail(eventId, {
      silentError: true,
      deferIfBusy: true
    }).always(function() {
      delete refreshState.inFlightDetailIds[eventKey];
      schedule();
      updateStatus();
    });
  }

  function process() {
    refreshState.timer = null;
    if (state.listRequestInProgress || isUiBusy()) {
      schedule();
      return;
    }

    var detailIds = getIds(refreshState.pendingDetailIds);
    refreshState.pendingDetailIds = {};
    detailIds.forEach(refreshDetail);

    var updatedIds = getIds(refreshState.pendingEventIds);
    var newItemIds = getIds(refreshState.pendingNewItemIds);
    refreshState.pendingEventIds = {};
    refreshState.pendingNewItemIds = {};

    if (!updatedIds.length && !newItemIds.length) {
      updateStatus();
      return;
    }

    refreshState.updateInProgress = true;
    updateStatus();
    var completed = false;
    var complete = function(addedCount) {
      if (completed) return;
      completed = true;
      try {
        if (addedCount > 0) {
          notify('새 GDS 변경 항목 ' + addedCount + '건이 추가되었습니다.', 'info');
        }
      } catch (error) {
        if (window.console && typeof window.console.error === 'function') {
          window.console.error('Dispatch 실시간 알림 처리 실패:', error);
        }
      } finally {
        refreshState.updateInProgress = false;
        try {
          updateStatus();
        } catch (error) {
          if (window.console && typeof window.console.error === 'function') {
            window.console.error('Dispatch 실시간 상태 갱신 실패:', error);
          }
        }
        try {
          schedule();
        } catch (error) {
          if (window.console && typeof window.console.error === 'function') {
            window.console.error('Dispatch 실시간 갱신 예약 실패:', error);
          }
        }
      }
    };
    try {
      history.refreshLogs(updatedIds, newItemIds, complete);
    } catch (error) {
      if (window.console && typeof window.console.error === 'function') {
        window.console.error('Dispatch 실시간 목록 갱신 실패:', error);
      }
      complete(0);
    }
  }

  function schedule() {
    if (refreshState.timer || refreshState.updateInProgress) return;
    if (!hasPendingWork()) return;
    refreshState.timer = setTimeout(process, 500);
  }

  refresh.request = function(eventIds, options) {
    if (!state.liveRefreshEnabled) return;

    options = options || {};
    var visibleIds = {};
    state.items.forEach(function(item) {
      visibleIds[String(item.id)] = true;
    });
    var isLatestPage = state.page === 1 &&
      ($('#log_order').val() || 'desc') === 'desc';
    var latestVisibleId = state.items.reduce(function(latestId, item) {
      return Math.max(latestId, Number(item.id) || 0);
    }, 0);
    (options.force ? Object.keys(visibleIds) : (eventIds || [])).forEach(
      function(eventId) {
        if (eventId == null) return;
        var eventKey = String(eventId);
        if (visibleIds[eventKey]) {
          refreshState.pendingEventIds[eventKey] = true;
        } else if (
          isLatestPage &&
          (!state.items.length || Number(eventId) > latestVisibleId)
        ) {
          // 목록보다 최신인 미표시 이벤트만 현재 필터에 맞는 신규 행 후보로 조회한다.
          refreshState.pendingNewItemIds[eventKey] = true;
        }
      }
    );
    schedule();
    updateStatus();
  };

  refresh.isUiBusy = isUiBusy;

  refresh.deferDetail = function(eventId) {
    if (!state.liveRefreshEnabled) return;
    refreshState.pendingDetailIds[String(eventId)] = true;
    schedule();
    updateStatus();
  };

  refresh.onDetailsChanged = function() {
    schedule();
    updateStatus();
  };

  refresh.setEnabled = function(enabled) {
    state.liveRefreshEnabled = !!enabled;
    if (state.liveRefreshEnabled) {
      refresh.request([], {force: true});
      return;
    }

    refreshState.pendingEventIds = {};
    refreshState.pendingNewItemIds = {};
    refreshState.pendingDetailIds = {};
    if (!refreshState.updateInProgress && refreshState.timer) {
      clearTimeout(refreshState.timer);
      refreshState.timer = null;
    }
    updateStatus();
  };

  refresh.queueNewItems = function(data) {
    if (!data || !state.liveRefreshEnabled) return;
    if (state.page !== 1 || ($('#log_order').val() || 'desc') !== 'desc') return;

    var itemIds = Array.isArray(data.fp_item_ids)
      ? data.fp_item_ids
      : (data.fp_item_id == null ? [] : [data.fp_item_id]);
    itemIds.forEach(function(itemId) {
      if (itemId != null) {
        refreshState.pendingNewItemIds[String(itemId)] = true;
      }
    });
    schedule();
    updateStatus();
  };

  refresh.connectSocket = function() {
    if (typeof io === 'undefined') return;
    state.socket = io.connect(
      window.location.origin + '/' + PACKAGE_NAME + '/' + MODULE_NAME + '/' + PAGE_NAME
    );
    state.socket.on('dispatch_log_updated', function(data) {
      var ids = data && Array.isArray(data.fp_item_ids) ? data.fp_item_ids : [];
      refresh.request(ids);
    });
    state.socket.on('fp_item_added', refresh.queueNewItems);
    state.socket.on('connect', function() {
      refresh.request([], {force: true});
    });
  };

  $(document).on('pointerdown keydown', function() {
    refreshState.lastInteractionAt = Date.now();
  });
  $(window).on('scroll wheel touchstart', function() {
    refreshState.lastInteractionAt = Date.now();
  });

  history.refresh = refresh;
})(window.DispatchHistory, jQuery);
