// -----------------------------------------------------------------------------
// Dispatch History 컨트롤러
// -----------------------------------------------------------------------------
(function(history, $) {
  'use strict';

  var state = history.state;
  var pendingListRequest = null;
  // 응답 유실 후 사용자가 재시도할 시간을 충분히 보장하되,
  // 오래된 세션 키가 의도적인 새 재실행을 영구 차단하지 않도록 하루만 유지한다.
  var RETRY_REQUEST_ID_TTL_MS = 24 * 60 * 60 * 1000;

  function createRetryRequestId() {
    return Date.now().toString(36) + '-' +
      Math.random().toString(36).slice(2, 14);
  }

  function retryScopeKey(scope) {
    return String(scope.eventId) + ':' + (
      scope.groupId == null ? '*' : String(scope.groupId)
    );
  }

  function readStoredRetryRequestId(key) {
    var record = state.retryRequestIds[key];
    if (typeof record === 'string') {
      record = {id: record, createdAt: Date.now()};
    }
    if (!record) {
      try {
        var stored = window.sessionStorage.getItem('gdsDispatchRetry:' + key);
        if (stored) {
          try {
            record = JSON.parse(stored);
          } catch (parseError) {
            // 이전 화면이 저장한 원시 요청 ID는 이번 한 번만 만료 시각을 보충한다.
            record = /^[a-z0-9-]{1,64}$/.test(stored)
              ? {id: stored, createdAt: Date.now()}
              : null;
          }
        }
      } catch (error) {
        record = null;
      }
    }
    if (!record || typeof record.id !== 'string' ||
        typeof record.createdAt !== 'number' ||
        Date.now() - record.createdAt > RETRY_REQUEST_ID_TTL_MS ||
        record.createdAt > Date.now()) {
      clearRetryRequestIds([key]);
      return null;
    }
    state.retryRequestIds[key] = record;
    return record.id;
  }

  function storeRetryRequestId(key, requestId) {
    var record = {id: requestId, createdAt: Date.now()};
    state.retryRequestIds[key] = record;
    try {
      window.sessionStorage.setItem(
        'gdsDispatchRetry:' + key,
        JSON.stringify(record)
      );
    } catch (error) {
      // 세션 저장소를 사용할 수 없어도 현재 화면에서는 메모리 상태로 중복을 방지한다.
    }
  }

  function getRetryRequestId(scope) {
    var key = retryScopeKey(scope);
    var requestId = readStoredRetryRequestId(key) || createRetryRequestId();
    storeRetryRequestId(key, requestId);
    return requestId;
  }

  function getRetryRequestIds(scopes) {
    var requestIds = {};
    (scopes || []).forEach(function(scope) {
      var key = retryScopeKey(scope);
      requestIds[key] = getRetryRequestId(scope);
    });
    return requestIds;
  }

  function clearRetryRequestIds(keys) {
    (keys || []).forEach(function(key) {
      delete state.retryRequestIds[key];
      try {
        window.sessionStorage.removeItem('gdsDispatchRetry:' + key);
      } catch (error) {
        // 메모리 캐시 삭제는 세션 저장소 오류와 무관하게 수행한다.
      }
    });
  }

  function isEventRetryBusy(eventId) {
    var prefix = String(eventId) + ':';
    return Object.keys(state.retryInProgress).some(function(key) {
      return key.indexOf(prefix) === 0;
    });
  }

  function isActionRetryBusy(eventId, groupId) {
    return !!state.retryInProgress[String(eventId) + ':*'] ||
      !!state.retryInProgress[String(eventId) + ':' + String(groupId)];
  }

  function updateRetryButtons() {
    $('#log_list_tbody .event-retry-btn').each(function() {
      var button = $(this);
      var busy = isEventRetryBusy(button.data('id'));
      button.prop('disabled', busy);
      if (busy) button.attr('title', '같은 이벤트의 재실행 요청을 처리 중입니다.');
      else button.removeAttr('title');
    });

    $('#log_list_tbody .event-action-retry-btn').each(function() {
      var button = $(this);
      var groupRunning = String(button.data('group-running')) === '1';
      var busy = isActionRetryBusy(
        button.data('event-id'), button.data('group-id'),
      );
      button.prop('disabled', groupRunning || busy);
      if (busy) button.attr('title', '같은 그룹의 재실행 요청을 처리 중입니다.');
      else if (!groupRunning) button.attr('title', '이 동작 재실행');
    });
  }

  function retryScopeConflicts(scope, other) {
    if (String(scope.eventId) !== String(other.eventId)) return false;
    return scope.groupId == null || other.groupId == null ||
      String(scope.groupId) === String(other.groupId);
  }

  function acquireRetryScopes(scopes) {
    var uniqueScopes = [];
    (scopes || []).forEach(function(scope) {
      var key = retryScopeKey(scope);
      if (!uniqueScopes.some(function(item) {
        return retryScopeKey(item) === key;
      })) uniqueScopes.push(scope);
    });

    for (var i = 0; i < uniqueScopes.length; i += 1) {
      var scope = uniqueScopes[i];
      var busy = Object.keys(state.retryInProgress).some(function(key) {
        var parts = key.split(':');
        return retryScopeConflicts(scope, {
          eventId: parts[0],
          groupId: parts[1] === '*' ? null : parts[1]
        });
      });
      if (busy) return null;
      for (var j = i + 1; j < uniqueScopes.length; j += 1) {
        if (retryScopeConflicts(scope, uniqueScopes[j])) return null;
      }
    }

    var keys = uniqueScopes.map(retryScopeKey);
    keys.forEach(function(key) {
      state.retryInProgress[key] = true;
    });
    updateRetryButtons();
    updateSelectionUI();
    return keys;
  }

  function releaseRetryScopes(keys) {
    (keys || []).forEach(function(key) {
      delete state.retryInProgress[key];
    });
    updateRetryButtons();
    updateSelectionUI();
  }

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
      selectedCount === 0 || state.bulkRetryInProgress ||
        state.items.some(function(item) {
          return state.selectedEventIds[String(item.id)] &&
            isEventRetryBusy(item.id);
        })
    );
    updateRetryButtons();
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
        updateRetryButtons();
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
    var scopes = options.scopes || [];
    var retryScopeKeys = acquireRetryScopes(scopes);
    if (retryScopeKeys === null) {
      notify('같은 이벤트 또는 그룹의 재실행 요청을 이미 처리하고 있습니다.', 'warning');
      if (typeof options.onComplete === 'function') options.onComplete();
      return false;
    }
    var requestIds = getRetryRequestIds(scopes);
    var requestId = scopes.length
      ? requestIds[retryScopeKey(scopes[0])]
      : null;
    var requestArgs = typeof args === 'function'
      ? args(requestId, requestIds)
      : args;

    history.request(command, requestArgs, {
      success: function(ret) {
        if (ret.ret !== 'success') {
          // warning/partial/danger 응답은 일부만 접수됐거나 재시도가
          // 아직 불가능할 수 있으므로 같은 요청 ID로 안전하게 재요청한다.
          return;
        }
        // 서버가 요청을 완전히 접수했거나 이미 접수된 요청임을 확인한 경우에만
        // 키를 제거해 다음 의도적 재실행이 새 요청 ID를 사용하도록 한다.
        clearRetryRequestIds(retryScopeKeys);
        history.refresh.request(eventIds);
        if (typeof options.onSuccess === 'function') options.onSuccess(ret);
      },
      error: function() {
        notify(
          options.errorMessage || '재실행 요청에 실패했습니다. 서버 연결 상태를 확인하세요.',
          'danger'
        );
      },
      complete: function() {
        releaseRetryScopes(retryScopeKeys);
        if (typeof options.onComplete === 'function') options.onComplete();
      }
    });
    return true;
  }

  function loadSavedState() {
    var loaded = false;
    var loadDefaultList = function() {
      if (loaded) return;
      loaded = true;
      history.loadLogs(1);
    };
    history.request('dispatch_log_state', ['get'], {
      success: function(ret) {
        if (!ret || ret.ret !== 'success') {
          loadDefaultList();
          return;
        }
        loaded = true;
        var saved = ret.state || {};
        $('#log_per_page').val(String(saved.per_page || 10));
        $('#log_order').val(saved.order || 'desc');
        $('#log_status').val(saved.status || 'all');
        $('#log_mode').val(saved.mode || 'all');
        $('#log_scan_mode').val(saved.scan_mode || 'all');
        $('#log_search').val(saved.search || '');
        history.loadLogs(parseInt(saved.page || 1, 10));
      },
      error: loadDefaultList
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
          function(requestId) { return [eventId, requestId]; },
          [eventId],
          {
            scopes: [{eventId: eventId}]
          }
        );
      }
    );
  }

  function runActionRetry(button) {
    var payload = {
      event_id: button.data('event-id'),
      group_id: button.data('group-id'),
      destination_id: button.data('destination-id'),
      request_id: null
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
          function(requestId) {
            payload.request_id = requestId;
            return [JSON.stringify(payload)];
          },
          [payload.event_id],
          {
            scopes: [{
              eventId: payload.event_id,
              groupId: payload.group_id
            }],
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
          function(_requestId, requestIds) {
            var eventRequestIds = {};
            eventIds.forEach(function(eventId) {
              eventRequestIds[String(eventId)] = requestIds[
                retryScopeKey({eventId: eventId})
              ];
            });
            return [JSON.stringify({
              event_ids: eventIds,
              request_ids: eventRequestIds
            })];
          },
          eventIds,
          {
            scopes: eventIds.map(function(eventId) {
              return {eventId: eventId};
            }),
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
