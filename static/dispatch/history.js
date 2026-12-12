// -----------------------------------------------------------------------------
// Dispatch History 컨트롤러
// -----------------------------------------------------------------------------
(function(history, $) {
  'use strict';

  var state = history.state;
  var pendingListRequest = null;

  function getFilterState(page) {
    return {
      page: page || state.page || 1,
      per_page: $('#log_per_page').val() || '10',
      order: $('#log_order').val() || 'desc',
      status: $('#log_status').val() || 'all',
      mode: $('#log_mode').val() || 'all',
      scan_mode: $('#log_scan_mode').val() || 'all',
      search: $('#log_search').val() || ''
    };
  }

  function updateSelectionUI() {
    var visibleIds = {};
    state.items.forEach(function(item) {
      visibleIds[String(item.id)] = true;
    });
    Object.keys(state.selectedEventIds).forEach(function(eventId) {
      if (!visibleIds[eventId]) delete state.selectedEventIds[eventId];
    });

    var selectedCount = 0;
    state.items.forEach(function(item) {
      if (state.selectedEventIds[String(item.id)]) selectedCount += 1;
    });

    $('#log_list_tbody .event-select-checkbox').each(function() {
      var eventId = String($(this).data('event-id'));
      $(this)
        .prop('checked', !!state.selectedEventIds[eventId])
        .prop('disabled', state.bulkRetryInProgress);
    });

    var allSelected = state.items.length > 0 &&
      selectedCount === state.items.length;
    $('#dispatch_log_select_page')
      .prop('checked', allSelected)
      .prop('indeterminate', selectedCount > 0 && !allSelected)
      .prop('disabled', state.bulkRetryInProgress);
    $('#dispatch_log_selected_count').text(selectedCount + '개 선택');
    $('#dispatch_log_bulk_retry_btn, #dispatch_log_bulk_failed_retry_btn').prop(
      'disabled',
      selectedCount === 0 || state.bulkRetryInProgress
    );
  }

  function updatePagination(total, page, totalPages) {
    state.total = total;
    state.totalPages = totalPages;
    $('#dispatch_log_total_events').text('총 ' + total + '개');
    $('.log-page-input')
      .val(page)
      .attr('min', 1)
      .attr('max', totalPages);
    $('.log-total-pages').text('/ ' + totalPages);
    $('.log-prev-btn').prop('disabled', page <= 1);
    $('.log-next-btn').prop('disabled', page >= totalPages);
  }

  function createLoadCompletion(options) {
    var completed = false;
    return function(deferred) {
      if (completed) return;
      completed = true;
      if (typeof options.onComplete === 'function') {
        options.onComplete(!!deferred);
      }
    };
  }

  function buildListFilterOptions(filterState) {
    return {
      order: filterState.order,
      status: filterState.status,
      mode: filterState.mode,
      scan_mode: filterState.scan_mode,
      search: filterState.search
    };
  }

  function finishListRequest() {
    if (pendingListRequest) {
      var nextRequest = pendingListRequest;
      pendingListRequest = null;
      requestLogList(
        nextRequest.requestId,
        nextRequest.page,
        nextRequest.filterState,
        nextRequest.filterOptions,
        nextRequest.complete
      );
      return;
    }
    state.listRequestInProgress = false;
  }

  function requestLogList(requestId, page, filterState, filterOptions, complete) {
    var perPage = parseInt(filterState.per_page || '10', 10);
    history.request(
      'dispatch_log_list',
      [page, perPage, JSON.stringify(filterOptions)],
      {
        success: function(ret) {
          try {
            if (requestId !== state.listRequestId) {
              complete(false);
              return;
            }
            if (ret.ret !== 'success') {
              complete(false);
              return;
            }
            state.items = ret.list || [];
            state.page = parseInt(ret.page || page, 10);
            state.totalPages = Math.max(
              1,
              parseInt(ret.total_pages || Math.ceil((ret.total || 0) / perPage), 10)
            );
            history.view.renderLogTable(state.items, state.selectedEventIds);
            updateSelectionUI();
            updatePagination(ret.total || 0, state.page, state.totalPages);
            complete(false);
          } finally {
            finishListRequest();
          }
        },
        error: function() {
          try {
            if (requestId === state.listRequestId) {
              notify('배포 실행 이력 목록을 불러오지 못했습니다.', 'danger');
            }
            complete(false);
          } finally {
            finishListRequest();
          }
        }
      }
    );
  }

  history.loadLogs = function(page, options) {
    options = options || {};
    if (!options.preserveSelection) {
      state.selectedEventIds = {};
      updateSelectionUI();
    }

    var requestId = ++state.listRequestId;
    state.page = Math.max(1, parseInt(page || state.page || 1, 10) || 1);
    var filterState = getFilterState(state.page);
    var filterOptions = buildListFilterOptions(filterState);
    var complete = createLoadCompletion(options);
    var request = {
      requestId: requestId,
      page: state.page,
      filterState: filterState,
      filterOptions: filterOptions,
      complete: complete
    };
    if (state.listRequestInProgress) {
      if (pendingListRequest) pendingListRequest.complete(false);
      pendingListRequest = request;
      return;
    }

    state.listRequestInProgress = true;
    requestLogList(
      request.requestId,
      request.page,
      request.filterState,
      request.filterOptions,
      request.complete
    );
  };

  history.refreshLogs = function(updatedIds, newItemIds, onComplete) {
    var requestId = state.listRequestId;
    var filterState = getFilterState(state.page);
    var payload = {
      updated_ids: updatedIds || [],
      new_item_ids: newItemIds || [],
      page: filterState.page,
      order: filterState.order,
      filters: {
        status: filterState.status,
        mode: filterState.mode,
        scan_mode: filterState.scan_mode,
        search: filterState.search
      }
    };
    history.request('dispatch_log_updates', [JSON.stringify(payload)], {
      success: function(ret) {
        if (requestId !== state.listRequestId) {
          if (state.liveRefreshEnabled) {
            history.refresh.request(updatedIds);
            history.refresh.queueNewItems({fp_item_ids: newItemIds});
          }
          if (typeof onComplete === 'function') onComplete(0);
          return;
        }
        if (!state.liveRefreshEnabled || ret.ret !== 'success') {
          if (typeof onComplete === 'function') onComplete(0);
          return;
        }

        (ret.updated || []).forEach(function(item) {
          history.view.updateLogRow(item);
          if (history.view.isDetailOpen(item.id)) {
            history.refresh.deferDetail(item.id);
          }
        });

        var addedCount = 0;
        if (filterState.page === 1 && filterState.order === 'desc') {
          addedCount = history.view.addLogRows(
            ret.new_items || [], state.selectedEventIds
          );
        }
        if (addedCount) {
          updateSelectionUI();
          var perPage = parseInt(filterState.per_page || '10', 10);
          state.total += addedCount;
          state.totalPages = Math.max(
            1, Math.ceil(state.total / perPage)
          );
          updatePagination(state.total, state.page, state.totalPages);
        }
        if (typeof onComplete === 'function') onComplete(addedCount);
      },
      error: function() {
        if (typeof onComplete === 'function') onComplete(0);
      }
    });
  };

  history.fetchDetail = function(eventId, options) {
    options = options || {};
    var eventKey = String(eventId);
    if (!history.view.isDetailOpen(eventKey)) return $.Deferred().resolve().promise();

    var requestToken = {};
    state.detailRequests[eventKey] = requestToken;
    var request = history.request('dispatch_event_detail', [eventId], {
      success: function(ret) {
        if (
          state.detailRequests[eventKey] !== requestToken ||
          !history.view.isDetailOpen(eventKey)
        ) return;
        if (ret.ret !== 'success') {
          if (options.closeOnError) {
            history.view.closeDetail(eventKey);
            history.refresh.onDetailsChanged();
          }
          return;
        }
        if (options.deferIfBusy && history.refresh.isUiBusy()) {
          history.refresh.deferDetail(eventKey);
          return;
        }
        history.view.showDetail(eventKey, ret.data || {});
      },
      error: function() {
        if (options.closeOnError && state.detailRequests[eventKey] === requestToken) {
          history.view.closeDetail(eventKey);
          history.refresh.onDetailsChanged();
        } else if (!options.silentError) {
          notify('이벤트 상세 내역을 불러오지 못했습니다.', 'danger');
        }
      }
    });
    request.always(function() {
      if (state.detailRequests[eventKey] === requestToken) {
        delete state.detailRequests[eventKey];
      }
    });
    return request;
  };

  function submitRetry(command, args, eventIds, options) {
    options = options || {};
    var button = options.button;
    if (button) button.prop('disabled', true);

    history.request(command, args, {
      success: function(ret) {
        if (ret.ret !== 'success') {
          if (button) button.prop('disabled', false);
          return;
        }
        history.refresh.request(eventIds);
        if (typeof options.onSuccess === 'function') options.onSuccess(ret);
        if (button) button.prop('disabled', false);
      },
      error: function() {
        if (button) button.prop('disabled', false);
        notify(
          options.errorMessage || '재실행 요청에 실패했습니다. 서버 연결 상태를 확인하세요.',
          'danger'
        );
      },
      complete: function() {
        if (typeof options.onComplete === 'function') options.onComplete();
      }
    });
  }

  function loadSavedState() {
    history.request('dispatch_log_state', ['get'], {
      success: function(ret) {
        if (ret.ret !== 'success') return;
        var saved = ret.state || {};
        $('#log_per_page').val(String(saved.per_page || 10));
        $('#log_order').val(saved.order || 'desc');
        $('#log_status').val(saved.status || 'all');
        $('#log_mode').val(saved.mode || 'all');
        $('#log_scan_mode').val(saved.scan_mode || 'all');
        $('#log_search').val(saved.search || '');
        history.loadLogs(parseInt(saved.page || 1, 10));
      }
    });
  }

  function runEventRetry(button) {
    var eventId = button.data('id');
    var item = state.items.find(function(row) {
      return String(row.id) === String(eventId);
    });
    open_action_confirm(
      'GDS 변경 이벤트 재실행 확인',
      '이 이벤트에 대해 기존 실행 그룹의 배포를 다시 실행하시겠습니까?',
      item ? '이벤트 #' + eventId + '\n' + (item.gds_path || '') : '이벤트 #' + eventId,
      '현재 활성화된 배포 그룹과 실행 계획으로 새 작업을 등록합니다.',
      function() {
        submitRetry(
          'dispatch_event_retry',
          [eventId],
          [eventId],
          {button: button}
        );
      }
    );
  }

  function runActionRetry(button) {
    var payload = {
      event_id: button.data('event-id'),
      group_id: button.data('group-id'),
      destination_id: button.data('destination-id')
    };
    var actionName = button.closest('tr').find('td:first').text();

    open_action_confirm(
      '이 동작 재실행 확인',
      '선택한 실행 동작 하나만 다시 실행하시겠습니까?',
      actionName + ' (이벤트 #' + payload.event_id + ')',
      '해당 그룹에 실행 중인 작업이 있으면 등록되지 않습니다.',
      function() {
        submitRetry(
          'dispatch_event_action_retry',
          [JSON.stringify(payload)],
          [payload.event_id],
          {
            button: button,
            errorMessage: '실행 동작 재실행 요청에 실패했습니다. 서버 연결 상태를 확인하세요.',
          }
        );
      }
    );
  }

  function runSelectedBulkRetry(options) {
    var eventIds = state.items
      .filter(function(item) {
        return !!state.selectedEventIds[String(item.id)];
      })
      .map(function(item) {
        return item.id;
      });
    if (!eventIds.length || state.bulkRetryInProgress) return;

    var target = eventIds.slice(0, 10).map(function(eventId) {
      return '이벤트 #' + eventId;
    }).join(', ');
    if (eventIds.length > 10) target += ' 외 ' + (eventIds.length - 10) + '개';

    open_action_confirm(
      options.title,
      options.question,
      target,
      options.description,
      function() {
        state.bulkRetryInProgress = true;
        updateSelectionUI();
        submitRetry(
          options.command,
          [JSON.stringify({event_ids: eventIds})],
          eventIds,
          {
            onSuccess: function() {
              state.selectedEventIds = {};
              updateSelectionUI();
            },
            onComplete: function() {
              state.bulkRetryInProgress = false;
              updateSelectionUI();
            },
            errorMessage: options.errorMessage
          }
        );
      }
    );
  }

  function runBulkRetry() {
    runSelectedBulkRetry({
      title: '선택 이벤트 일괄 재실행 확인',
      question: '선택한 GDS 변경 이벤트의 배포 그룹을 현재 설정 기준으로 다시 실행하시겠습니까?',
      description: '실행 중이거나 활성 배포 그룹이 없는 이벤트는 건너뛰며, 등록된 작업은 기존 Worker가 처리합니다.',
      command: 'dispatch_event_retry_bulk',
      errorMessage: '일괄 재실행 요청에 실패했습니다. 서버 연결 상태를 확인하세요.'
    });
  }

  function runBulkFailedRetry() {
    runSelectedBulkRetry({
      title: '선택 실패 재실행 확인',
      question: '선택한 이벤트에서 현재 실패한 실행 동작만 다시 실행하시겠습니까?',
      description: '성공하거나 실행하지 않은 동작은 제외합니다. 현재 활성 그룹·실행 동작 조건에 맞지 않거나 대기 또는 실행 중인 그룹은 건너뜁니다.',
      command: 'dispatch_event_retry_failed_bulk',
      errorMessage: '실패 동작 재실행 요청에 실패했습니다. 서버 연결 상태를 확인하세요.'
    });
  }

  function bindSelectionEvents() {
    $('body').on('change', '.event-select-checkbox', function() {
      var eventId = String($(this).data('event-id'));
      if ($(this).is(':checked')) {
        state.selectedEventIds[eventId] = true;
      } else {
        delete state.selectedEventIds[eventId];
      }
      updateSelectionUI();
    });

    $('#dispatch_log_select_page').on('change', function() {
      var selected = $(this).is(':checked');
      state.items.forEach(function(item) {
        var eventId = String(item.id);
        if (selected) {
          state.selectedEventIds[eventId] = true;
        } else {
          delete state.selectedEventIds[eventId];
        }
      });
      updateSelectionUI();
    });
  }

  function bindDetailEvents() {
    $('body').on('click', '.event-detail-btn', function() {
      var eventId = $(this).data('id');
      var opened = history.view.toggleDetail(eventId, function(id) {
        history.view.showLoadingDetail(id);
        history.fetchDetail(id, {closeOnError: true});
      });
      if (!opened) history.refresh.onDetailsChanged();
    });

    $('body').on('click', '#dispatch_log_collapse_all_btn', function() {
      history.view.collapseAll();
      history.refresh.onDetailsChanged();
    });
  }

  function bindRetryEvents() {
    $('#dispatch_log_bulk_retry_btn').on('click', runBulkRetry);
    $('#dispatch_log_bulk_failed_retry_btn').on('click', runBulkFailedRetry);
    $('body').on('click', '.event-retry-btn', function() {
      runEventRetry($(this));
    });
    $('body').on('click', '.event-action-retry-btn', function() {
      runActionRetry($(this));
    });
  }

  function goToPage(input) {
    var page = parseInt(input.val(), 10);
    if (!Number.isInteger(page) || page < 1 || page > state.totalPages) {
      notify('이동할 페이지는 1부터 ' + state.totalPages + ' 사이로 입력하세요.', 'warning');
      input.val(state.page);
      return;
    }
    history.loadLogs(page);
  }

  function bindFilterEvents() {
    $('#log_filter_form').on('submit', function(event) {
      event.preventDefault();
      history.loadLogs(1);
    });
    $('#log_search_btn').on('click', function() {
      history.loadLogs(1);
    });
    $('#log_reset_btn').on('click', function() {
      $('#log_per_page').val('10');
      $('#log_order').val('desc');
      $('#log_status').val('all');
      $('#log_mode').val('all');
      $('#log_scan_mode').val('all');
      $('#log_search').val('');
      history.loadLogs(1);
    });
    $('#log_order, #log_status, #log_mode, #log_scan_mode, #log_per_page')
      .on('change', function() {
        history.loadLogs(1);
      });

    $('body').on('click', '.log-prev-btn', function() {
      if (state.page > 1) history.loadLogs(state.page - 1);
    });
    $('body').on('click', '.log-next-btn', function() {
      if (state.page < state.totalPages) history.loadLogs(state.page + 1);
    });
    $('body').on('click', '.log-page-go-btn', function() {
      goToPage($(this).closest('.input-group').find('.log-page-input'));
    });
    $('body').on('keydown', '.log-page-input', function(event) {
      if (event.key === 'Enter') {
        event.preventDefault();
        goToPage($(this));
      }
    });
  }

  function initLiveRefreshToggle() {
    state.liveRefreshEnabled = true;
    var toggle = $('#dispatch_log_live_refresh');
    toggle
      .prop('checked', true)
      .bootstrapToggle({on: '갱신', off: '유지'});
    toggle
      .off('change.dispatchLogRefresh')
      .on('change.dispatchLogRefresh', function() {
        history.refresh.setEnabled($(this).is(':checked'));
      });
  }

  history.init = function() {
    initLiveRefreshToggle();
    bindSelectionEvents();
    bindDetailEvents();
    bindRetryEvents();
    bindFilterEvents();
    loadSavedState();
    history.refresh.connectSocket();
  };

  $(document).ready(history.init);
})(window.DispatchHistory, jQuery);
