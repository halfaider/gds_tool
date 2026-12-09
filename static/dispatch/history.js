// -----------------------------------------------------------------------------
// 배포 실행 이력 조회 및 표시
// -----------------------------------------------------------------------------
function get_log_filter_state(page) {
  return {
    page: page || current_log_page || 1,
    per_page: $('#log_per_page').val() || '10',
    order: $('#log_order').val() || 'desc',
    status: $('#log_status').val() || 'all',
    mode: $('#log_mode').val() || 'all',
    scan_mode: $('#log_scan_mode').val() || 'all',
    search: $('#log_search').val() || ''
  };
}

function update_dispatch_event_selection_ui() {
  var visibleIds = {};
  current_log_list.forEach(function(item) {
    visibleIds[String(item.id)] = true;
  });
  Object.keys(selected_dispatch_event_ids).forEach(function(eventId) {
    if (!visibleIds[eventId]) delete selected_dispatch_event_ids[eventId];
  });

  var selectedCount = 0;
  current_log_list.forEach(function(item) {
    if (selected_dispatch_event_ids[String(item.id)]) selectedCount += 1;
  });

  $('#log_list_tbody .event-select-checkbox').each(function() {
    var eventId = String($(this).data('event-id'));
    $(this)
      .prop('checked', !!selected_dispatch_event_ids[eventId])
      .prop('disabled', dispatch_event_bulk_retry_in_progress);
  });

  var allSelected = current_log_list.length > 0 &&
    selectedCount === current_log_list.length;
  $('#dispatch_log_select_page')
    .prop('checked', allSelected)
    .prop('indeterminate', selectedCount > 0 && !allSelected)
    .prop('disabled', dispatch_event_bulk_retry_in_progress);
  $('#dispatch_log_selected_count').text(selectedCount + '개 선택');
  $('#dispatch_log_bulk_retry_btn').prop(
    'disabled',
    selectedCount === 0 || dispatch_event_bulk_retry_in_progress
  );
}

function load_log_state() {
  globalSendCommandPage('dispatch_log_state', 'get', null, null, function(ret){
    if (ret.ret !== 'success') return;
    var state = ret.state || {};
    $('#log_per_page').val(String(state.per_page || 10));
    $('#log_order').val(state.order || 'desc');
    $('#log_status').val(state.status || 'all');
    $('#log_mode').val(state.mode || 'all');
    $('#log_scan_mode').val(state.scan_mode || 'all');
    $('#log_search').val(state.search || '');
    load_logs(parseInt(state.page || 1, 10));
  });
}

function load_logs(page, options) {
  options = options || {};
  if (!options.preserveNewItems) {
    dispatch_log_overflow_item_ids = {};
  }
  if (!options.preserveSelection) {
    selected_dispatch_event_ids = {};
    update_dispatch_event_selection_ui();
  }
  var requestId = ++dispatch_log_list_request_id;
  current_log_page = Math.max(1, parseInt(page || 1, 10) || 1);
  var state = get_log_filter_state(current_log_page);
  var onCompleteCalled = false;
  var perPage = parseInt(state.per_page || '10', 10);
  var filterOpt = {
    order: state.order,
    status: state.status,
    mode: state.mode,
    scan_mode: state.scan_mode,
    search: state.search,
    new_item_ids: current_log_page === 1 && state.order === 'desc'
      ? Object.keys(dispatch_log_overflow_item_ids)
      : []
  };
  var onComplete = function(deferred) {
    if (onCompleteCalled) return;
    onCompleteCalled = true;
    if (typeof options.onComplete === 'function') options.onComplete(!!deferred);
  };
  var loadList = function() {
    globalSendCommandPage('dispatch_log_list', current_log_page, perPage, JSON.stringify(filterOpt), function(ret){
      if (requestId !== dispatch_log_list_request_id) {
        onComplete(false);
        return;
      }
      if (options.deferIfBusy && is_dispatch_log_ui_busy()) {
        onComplete(true);
        return;
      }
      if (options.preserveNewItems && !dispatch_log_live_refresh_enabled) {
        onComplete(false);
        return;
      }
      if (ret.ret === 'success') {
        var scrollTop = $(window).scrollTop();
        current_log_list = ret.list || [];
        var total = ret.total || 0;
        current_log_page = parseInt(ret.page || 1, 10);
        current_log_total_pages = Math.max(1, parseInt(ret.total_pages || Math.ceil(total / perPage), 10));
        if (options.preserveNewItems && current_log_page === 1 && state.order === 'desc') {
          merge_live_dispatch_log_table();
        } else {
          render_log_table();
        }
        update_dispatch_event_selection_ui();
        $('#dispatch_log_total_events').text('총 ' + total + '개');
        $('.log-page-input')
          .val(current_log_page)
          .attr('min', 1)
          .attr('max', current_log_total_pages);
        $('.log-total-pages').text('/ ' + current_log_total_pages);
        $('.log-prev-btn').prop('disabled', current_log_page <= 1);
        $('.log-next-btn').prop('disabled', current_log_page >= current_log_total_pages);
        if (options.preserveScroll) $(window).scrollTop(scrollTop);
      }
      onComplete(false);
    });
  };

  if (options.skipStateSave) {
    loadList();
    return;
  }
  globalSendCommandPage('dispatch_log_state', 'save', JSON.stringify(state), null, function(saved){
    if (requestId !== dispatch_log_list_request_id || saved.ret !== 'success') {
      onComplete(false);
      return;
    }
    loadList();
  });
}

function badge_for_retry_state(retryState) {
  var labels = {
    WAITING: '재시도 대기',
    RUNNING: '재시도 중'
  };
  var classes = {
    WAITING: 'secondary',
    RUNNING: 'info'
  };
  var label = labels[retryState] || retryState || '알 수 없음';
  var css = classes[retryState] || 'dark';
  return '<span class="badge badge-' + css + '">' + escapeHtml(label) + '</span>';
}

function badge_for_status(status) {
  var labels = {
    PENDING: '대기',
    RUNNING: '전송 중',
    SUCCESS: '성공',
    PARTIAL: '일부 실패',
    FAILED: '실패',
    FAIL: '실패',
    TIMEOUT: '시간 초과',
    NETWORK_ERROR: '네트워크 오류',
    ERROR: '오류',
    NOT_RUN: '미실행'
  };
  var classes = {
    PENDING: 'secondary',
    RUNNING: 'info',
    SUCCESS: 'success',
    PARTIAL: 'warning',
    FAILED: 'danger',
    FAIL: 'danger',
    TIMEOUT: 'warning',
    NETWORK_ERROR: 'warning',
    ERROR: 'danger',
    NOT_RUN: 'light'
  };
  var label = labels[status] || status || '알 수 없음';
  var css = classes[status] || 'dark';
  return '<span class="badge badge-' + css + '">' + escapeHtml(label) + '</span>';
}

// -----------------------------------------------------------------------------
// 실시간 이력 갱신 및 상세 상태 갱신
// -----------------------------------------------------------------------------
function is_dispatch_log_ui_busy() {
  var selection = window.getSelection ? window.getSelection() : null;
  return $('.modal.show').length > 0 ||
    (selection && !selection.isCollapsed) ||
    Date.now() - dispatch_log_last_interaction < 1200;
}

function schedule_dispatch_log_refresh() {
  if (
    !dispatch_log_live_refresh_enabled ||
    !dispatch_log_refresh_pending ||
    dispatch_log_refresh_timer ||
    dispatch_log_refresh_in_progress
  ) return;
  dispatch_log_refresh_timer = setTimeout(function() {
    dispatch_log_refresh_timer = null;
    if (!dispatch_log_refresh_pending) return;
    if (!dispatch_log_live_refresh_enabled) {
      dispatch_log_refresh_pending = false;
      update_dispatch_log_live_status();
      return;
    }
    if (is_dispatch_log_ui_busy()) {
      schedule_dispatch_log_refresh();
      return;
    }

    dispatch_log_refresh_pending = false;
    dispatch_log_refresh_in_progress = true;
    update_dispatch_log_live_status();
    load_logs(current_log_page, {
      preserveScroll: true,
      preserveNewItems: true,
      preserveSelection: true,
      skipStateSave: true,
      deferIfBusy: true,
      onComplete: function(deferred) {
        dispatch_log_refresh_in_progress = false;
        if (deferred) dispatch_log_refresh_pending = true;
        if (dispatch_log_refresh_pending) {
          schedule_dispatch_log_refresh();
        }
        update_dispatch_log_live_status();
      }
    });
  }, 1000);
}

function has_dispatch_log_detail_refresh_work() {
  return !!dispatch_log_detail_refresh_timer ||
    Object.keys(dispatch_log_detail_refresh_pending_ids).length > 0 ||
    Object.keys(dispatch_log_detail_refresh_in_progress_ids).some(function(key) {
      return dispatch_log_detail_refresh_in_progress_ids[key] === true;
    });
}

function update_dispatch_log_live_status() {
  var pending = dispatch_log_refresh_pending ||
    dispatch_log_refresh_in_progress ||
    has_dispatch_log_detail_refresh_work();

  $('#dispatch_log_live_status').text(
    pending
      ? (dispatch_log_refresh_in_progress ? '실행 이력 갱신 중...' : '새 실행 상태 변경 감지')
      : ''
  );
}

function schedule_dispatch_log_detail_refresh() {
  if (dispatch_log_detail_refresh_timer) return;
  dispatch_log_detail_refresh_timer = setTimeout(function() {
    dispatch_log_detail_refresh_timer = null;
    var eventIds = Object.keys(dispatch_log_detail_refresh_pending_ids);
    dispatch_log_detail_refresh_pending_ids = {};

    if (is_dispatch_log_ui_busy()) {
      eventIds.forEach(function(eventId) {
        dispatch_log_detail_refresh_pending_ids[eventId] = true;
      });
      update_dispatch_log_live_status();
      schedule_dispatch_log_detail_refresh();
      return;
    }

    eventIds.forEach(refresh_open_event_detail_status);
    update_dispatch_log_live_status();
  }, 400);
}

function request_open_event_detail_refresh(itemIds, force) {
  var itemIdSet = {};
  (itemIds || []).forEach(function(itemId) {
    itemIdSet[String(itemId)] = true;
  });

  $('#log_list_tbody .event-detail-row').each(function() {
    var eventId = String($(this).data('event-id'));
    if (force || itemIdSet[eventId]) {
      dispatch_log_detail_refresh_pending_ids[eventId] = true;
    }
  });
  if (Object.keys(dispatch_log_detail_refresh_pending_ids).length > 0) {
    schedule_dispatch_log_detail_refresh();
  }
  update_dispatch_log_live_status();
}

function refresh_open_event_detail_status(eventId) {
  var eventKey = String(eventId);
  var detailRow = $('#log_list_tbody .event-detail-row').filter(function() {
    return String($(this).data('event-id')) === eventKey;
  });
  if (!detailRow.length) return;

  if (dispatch_log_detail_refresh_in_progress_ids[eventKey]) {
    dispatch_log_detail_refresh_pending_ids[eventKey] = true;
    return;
  }
  dispatch_log_detail_refresh_in_progress_ids[eventKey] = true;

  globalSendCommandPage('dispatch_event_detail', eventId, null, null, function(ret) {
    dispatch_log_detail_refresh_in_progress_ids[eventKey] = false;
    var currentDetailRow = $('#log_list_tbody .event-detail-row').filter(function() {
      return String($(this).data('event-id')) === eventKey;
    });
    if (ret.ret === 'success' && currentDetailRow.length) {
      if (is_dispatch_log_ui_busy()) {
        dispatch_log_detail_refresh_pending_ids[eventKey] = true;
      } else {
        update_open_event_detail_status(currentDetailRow, ret.data || {});
      }
    }
    if (dispatch_log_detail_refresh_pending_ids[eventKey]) {
      schedule_dispatch_log_detail_refresh();
    }
    update_dispatch_log_live_status();
  });
}

function update_open_event_detail_status(detailRow, eventData) {
  var scrollTop = $(window).scrollTop();
  var openDetails = detailRow.find('details').map(function() {
    return $(this).prop('open');
  }).get();
  var openStepScrolls = detailRow.find('.event-detail-steps').map(function() {
    return $(this).scrollTop();
  }).get();

  var activeElement = document.activeElement;
  var focusTarget = null;
  if (activeElement && $.contains(detailRow[0], activeElement)) {
    var activeButton = $(activeElement);
    if (activeButton.hasClass('event-action-retry-btn')) {
      focusTarget = {
        type: 'retry',
        eventId: activeButton.data('event-id'),
        groupId: activeButton.data('group-id'),
        destinationId: activeButton.data('destination-id')
      };
    } else if (activeElement.tagName.toLowerCase() === 'summary') {
      focusTarget = {
        type: 'summary',
        index: detailRow.find('summary').index(activeElement)
      };
    }
  }

  var content = detailRow.children('td').children('div').first();
  content.html(render_event_detail(eventData));

  detailRow.find('details').each(function(index) {
    if (openDetails[index]) $(this).prop('open', true);
  });
  detailRow.find('.event-detail-steps').each(function(index) {
    $(this).scrollTop(openStepScrolls[index] || 0);
  });

  if (focusTarget && focusTarget.type === 'retry') {
    var retryButton = detailRow.find('.event-action-retry-btn').filter(function() {
      var button = $(this);
      return String(button.data('event-id')) === String(focusTarget.eventId) &&
        String(button.data('group-id')) === String(focusTarget.groupId) &&
        String(button.data('destination-id')) === String(focusTarget.destinationId);
    }).first();
    if (retryButton.length && !retryButton.prop('disabled')) {
      retryButton.trigger('focus');
    }
  } else if (focusTarget && focusTarget.type === 'summary') {
    detailRow.find('summary').eq(focusTarget.index).trigger('focus');
  }
  $(window).scrollTop(scrollTop);
}

function request_dispatch_log_refresh(data, force) {
  var itemIds = data && Array.isArray(data.fp_item_ids) ? data.fp_item_ids : [];
  if (!force && !itemIds.length) return;

  if (force) {
    itemIds = current_log_list.map(function(item) { return item.id; });
  }

  // 목록 자동 갱신이 꺼져 있어도 펼쳐진 상세 내역의 실행 상태는 갱신한다.
  request_open_event_detail_refresh(itemIds, !!force);
  if (!dispatch_log_live_refresh_enabled) {
    update_dispatch_log_live_status();
    return;
  }

  dispatch_log_refresh_pending = true;
  update_dispatch_log_live_status();
  schedule_dispatch_log_refresh();
}

function queue_new_fp_item_notification(data) {
  if (!data) return;
  var itemIds = Array.isArray(data.fp_item_ids)
    ? data.fp_item_ids
    : (data.fp_item_id == null ? [] : [data.fp_item_id]);
  itemIds = itemIds.filter(function(itemId) {
    return itemId != null;
  });
  if (!itemIds.length) return;

  itemIds.forEach(function(itemId) {
    var itemKey = String(itemId);
    if (current_log_page === 1 && ($('#log_order').val() || 'desc') === 'desc') {
      dispatch_log_overflow_item_ids[itemKey] = true;
    }
  });
  if (!dispatch_log_live_refresh_enabled) return;

  itemIds.forEach(function(itemId) {
    pending_new_fp_item_ids[String(itemId)] = true;
  });
  request_dispatch_log_refresh({fp_item_ids: itemIds});
  if (new_fp_item_notification_timer) return;

  new_fp_item_notification_timer = setTimeout(function() {
    new_fp_item_notification_timer = null;
    var count = Object.keys(pending_new_fp_item_ids).length;
    pending_new_fp_item_ids = {};
    if (!count) return;

    notify(
      '새 GDS 변경 항목 ' + count + '건이 추가되었습니다.',
      'info'
    );
  }, 1000);
}

function connect_dispatch_socket() {
  if (typeof io === 'undefined') return;
  dispatch_log_socket = io.connect(
    window.location.origin + '/' + PACKAGE_NAME + '/' + MODULE_NAME + '/' + PAGE_NAME
  );
  dispatch_log_socket.on('dispatch_log_updated', request_dispatch_log_refresh);
  dispatch_log_socket.on('fp_item_added', queue_new_fp_item_notification);
  dispatch_log_socket.on('connect', function() {
    request_dispatch_log_refresh(null, true);
  });
}

$(document).on('pointerdown keydown', function() {
  dispatch_log_last_interaction = Date.now();
});
$(window).on('scroll wheel touchstart', function() {
  dispatch_log_last_interaction = Date.now();
});

function render_log_summary(item) {
  var counts = item.counts || {};
  var statusItems = [
    ['success', '성공', 'success'],
    ['failed', '실패', 'failed'],
    ['running', '전송 중', 'running'],
    ['pending', '대기', 'pending'],
    ['skipped', '미실행', 'muted']
  ];
  var summary = statusItems
    .filter(function(status) { return Number(counts[status[0]]) > 0; })
    .map(function(status) {
      return '<span class="log-status-item log-status-' + status[2] + '">' +
        escapeHtml(status[1]) + ' ' + escapeHtml(String(counts[status[0]])) +
        '</span>';
    });
  return summary.length
    ? '<span class="log-status-group">' + summary.join('') + '</span>'
    : '<span class="text-muted">실행 없음</span>';
}

function render_log_row(item) {
  var createdTimeParts = String(item.created_time || '').split(/[ T]/, 2);
  var createdTimeHtml =
    '<span class="d-block">' + escapeHtml(createdTimeParts[1] || '-') + '</span>' +
    '<span class="d-block">' + escapeHtml(createdTimeParts[0] || '-') + '</span>';
  var html = '<tr class="event-log-row" data-event-id="' + item.id + '">';
  html += '<td class="text-center"><input type="checkbox" class="event-select-checkbox" data-event-id="' + item.id + '" aria-label="이벤트 #' + item.id + ' 선택"></td>';
  html += '<td class="text-right text-nowrap">' + item.id + '</td>';
  html += '<td class="text-center text-nowrap">' + createdTimeHtml + '</td>';
  html += '<td class="text-nowrap">' + escapeHtml(item.mode || '-') + '</td>';
  html += '<td class="text-nowrap">' + escapeHtml(item.scan_mode || 'ADD') + '</td>';
  html += '<td class="text-nowrap">' + render_log_summary(item) + '</td>';
  html += '<td class="text-break dispatch-log-path" title="' + escapeHtml(item.gds_path || '') + '">' + escapeHtml(item.gds_path || '-') + '</td>';
  html += '<td class="text-right text-nowrap">';
  html += '<button type="button" class="btn btn-xs btn-outline-info mr-1 event-detail-btn" data-id="' + item.id + '">상세</button>';
  html += '<button type="button" class="btn btn-xs btn-outline-warning mr-1 event-retry-btn" data-id="' + item.id + '">재실행</button>';
  return html + '</td></tr>';
}

function render_log_table() {
  var scrollTop = $(window).scrollTop();
  var expandedDetails = [];
  $('#log_list_tbody .event-detail-row').each(function() {
    var detailRow = $(this);
    var eventId = String(detailRow.data('event-id'));
    var focusedElement = document.activeElement &&
      $.contains(detailRow[0], document.activeElement)
      ? document.activeElement
      : null;
    expandedDetails.push({
      eventId: eventId,
      row: detailRow.detach(),
      focusedElement: focusedElement
    });
  });

  var html = current_log_list.length
    ? current_log_list.map(render_log_row).join('')
    : '<tr><td colspan="8" class="text-center text-muted py-4">GDS 변경 이력이 없습니다.</td></tr>';
  var tbody = $('#log_list_tbody');
  tbody.html(html);
  expandedDetails.forEach(function(detail) {
    var eventRow = tbody.find('.event-log-row').filter(function() {
      return String($(this).data('event-id')) === detail.eventId;
    }).first();
    if (!eventRow.length) return;

    eventRow.after(detail.row);
    eventRow.find('.event-detail-btn')
      .text('접기')
      .removeClass('btn-outline-info')
      .addClass('btn-info');
    if (
      detail.focusedElement &&
      $.contains(detail.row[0], detail.focusedElement)
    ) {
      detail.focusedElement.focus();
    }
  });
  $(window).scrollTop(scrollTop);
}

function merge_live_dispatch_log_table() {
  var tbody = $('#log_list_tbody');
  var scrollTop = $(window).scrollTop();
  var anchorRow = tbody.find('.event-log-row').filter(function() {
    var row = $(this);
    return row.offset().top + row.outerHeight() > scrollTop;
  }).first();
  var anchorOffset = anchorRow.length
    ? anchorRow.offset().top - scrollTop
    : null;
  var existingRows = {};
  var focusedElement = document.activeElement;
  var focusTarget = null;

  // 기존 행과 상세 행을 한 쌍으로 보관한다. 노드를 재사용해 상세 펼침 상태를 유지한다.
  tbody.find('.event-log-row').each(function() {
    var row = $(this);
    var eventId = String(row.data('event-id'));
    var detailRow = row.next('.event-detail-row');
    if (focusedElement && (
      $.contains(row[0], focusedElement) ||
      (detailRow.length && $.contains(detailRow[0], focusedElement))
    )) {
      focusTarget = focusedElement;
    }
    existingRows[eventId] = {
      row: row.detach(),
      detail: detailRow.length ? detailRow.detach() : null
    };
  });

  tbody.empty();
  if (current_log_list.length === 0) {
    tbody.append(
      '<tr><td colspan="8" class="text-center text-muted py-4">GDS 변경 이력이 없습니다.</td></tr>'
    );
  } else {
    // 서버 응답 순서가 정렬의 단일 기준이다. 새 행뿐 아니라 기존 행도 같은 순서로 재배치한다.
    current_log_list.forEach(function(item) {
      var eventId = String(item.id);
      var existing = existingRows[eventId];
      var eventRow = existing ? existing.row : $(render_log_row(item));

      if (existing) {
        eventRow.children('td').eq(5).html(render_log_summary(item));
      }
      tbody.append(eventRow);

      if (existing && existing.detail) {
        tbody.append(existing.detail);
        eventRow.find('.event-detail-btn')
          .text('접기')
          .removeClass('btn-outline-info')
          .addClass('btn-info');
      }
    });
  }

  if (focusTarget && $.contains(document, focusTarget)) {
    $(focusTarget).trigger('focus');
  }
  if (anchorRow.length && $.contains(document, anchorRow[0]) && anchorOffset !== null) {
    $(window).scrollTop(anchorRow.offset().top - anchorOffset);
  } else {
    $(window).scrollTop(scrollTop);
  }
}

function render_event_detail_payload(label, value) {
  if (!value) return '';
  return '<details class="small mt-1"><summary>' + label +
    '</summary><pre class="border rounded event-detail-body p-2 mt-1 mb-1">' +
    escapeHtml(value) + '</pre></details>';
}

function render_event_detail(eventData) {
  var html = '';
  var groups = eventData.groups || [];
  if (!groups.length) {
    html += '<div class="text-muted text-center py-4">실행된 배포 그룹이 없습니다.</div>';
  }

  groups.forEach(function(groupItem, groupIndex) {
    html += '<div class="card event-detail-group" data-group-index="' + groupIndex + '">';
    html += '<div class="card-header py-2 d-flex justify-content-between align-items-center">';
    html += '<div><strong>' + escapeHtml(groupItem.group_name || ('그룹 #' + groupItem.group_id)) + '</strong> ';
    html += '<span class="event-detail-group-status">' +
      badge_for_status(groupItem.status || groupItem.job_status || 'NOT_RUN') +
      '</span>';
    if (groupItem.job_id) html += '<span class="small text-muted ml-2">작업 #' + groupItem.job_id + '</span>';
    html += '</div></div>';
    html += '<div class="card-body p-2">';
    html += '<div class="small text-muted mb-2">';
    if (groupItem.created_time) html += '접수: ' + escapeHtml(groupItem.created_time) + ' ';
    if (groupItem.started_time) html += '· 시작: ' + escapeHtml(groupItem.started_time) + ' ';
    if (groupItem.completed_time) html += '· 완료: ' + escapeHtml(groupItem.completed_time);
    if (groupItem.attempt_count) html += ' · 워커 복구 시도: ' + groupItem.attempt_count;
    if (groupItem.action_attempts) html += ' · 액션 재시도: ' + groupItem.action_attempts;
    html += '</div>';
    if (groupItem.last_error) {
      html += '<div class="alert alert-danger py-2 small mb-2">' + escapeHtml(groupItem.last_error) + '</div>';
    }

    var actions = groupItem.actions || [];
    if (!actions.length) {
      html += '<div class="text-muted small">실행 동작 기록이 없습니다.</div>';
    } else {
      html += '<div class="table-responsive event-detail-actions"><table class="table table-sm table-bordered mb-0 event-detail-table">';
      html += '<thead><tr><th>실행 동작</th><th class="dispatch-detail-type">유형</th><th class="dispatch-detail-status">상태</th><th class="dispatch-detail-actions text-right">작업</th></tr></thead><tbody>';
      actions.forEach(function(action, actionIndex) {
        html += '<tr class="event-detail-action-row" data-action-index="' + actionIndex + '">';
        html += '<td>' + escapeHtml(action.destination_name || ('배포 #' + action.destination_id)) + '</td>';
        html += '<td>' + escapeHtml(action.server_type || '이전 이력') + '</td>';
        html += '<td class="event-detail-action-status">' + (
          action.retry_state
            ? badge_for_retry_state(action.retry_state)
            : badge_for_status(action.status)
        ) + '</td>';
        html += '<td class="text-right text-nowrap">';
        var groupRunning = ['PENDING', 'RUNNING'].includes(groupItem.job_status);
        html += '<button type="button" class="btn btn-xs ' + (groupRunning ? 'btn-secondary' : 'btn-outline-warning') + ' event-action-retry-btn"' +
          ' data-event-id="' + eventData.id + '"' +
          ' data-group-id="' + (groupItem.group_id || '') + '"' +
          ' data-destination-id="' + (action.destination_id || '') + '"' +
          (groupRunning ? ' disabled title="그룹 작업이 실행 중이거나 대기 중입니다."' : ' title="이 동작 재실행"') + '>' +
          '이 동작 재실행</button>';
        html += '</td></tr>';

        (action.details || []).forEach(function(detail) {
          html += '<tr class="event-detail-extra-row"><td colspan="4">';
          html += '<div class="d-flex flex-wrap small text-muted mb-1">';
          html += '<span class="mr-3">시각: ' + escapeHtml(detail.created_time || '-') + '</span>';
          html += '<span class="mr-3">결과: ' + escapeHtml(detail.status || '-') + '</span>';
          html += '<span class="mr-3">HTTP: ' + escapeHtml(detail.status_code == null ? '-' : detail.status_code) + '</span>';
          html += '<span>소요: ' + escapeHtml(detail.elapsed_ms == null ? '-' : detail.elapsed_ms) + ' ms</span>';
          html += '</div>';
          if (detail.local_path) {
            html += '<div class="small text-break"><strong>로컬 경로:</strong> ' + escapeHtml(detail.local_path) + '</div>';
          }
          if (detail.request_method || detail.request_url) {
            html += '<div class="small text-break"><strong>요청:</strong> ' + escapeHtml([detail.request_method, detail.request_url].filter(Boolean).join(' ')) + '</div>';
          }
          if (detail.request_body) {
            html += render_event_detail_payload('요청 본문', detail.request_body);
          }
          if (detail.response_data) {
            html += render_event_detail_payload('응답 본문', detail.response_data);
          }
          if (detail.error_message) {
            html += '<div class="small text-danger mt-1"><strong>오류:</strong> ' + escapeHtml(detail.error_message) + '</div>';
          }
          html += '</td></tr>';
        });
      });
      html += '</tbody></table></div>';
    }
    html += '</div></div>';
  });
  return html;
}

function load_event_detail(eventId) {
  var button = $('.event-detail-btn[data-id="' + eventId + '"]');
  if (!button.length) return;

  globalSendCommandPage('dispatch_event_detail', eventId, null, null, function(ret) {
    if (ret.ret !== 'success') return;

    var row = $('#log_list_tbody .event-log-row').filter(function() {
      return String($(this).data('event-id')) === String(eventId);
    }).first();
    if (!row.length || row.next('.event-detail-row').length) return;

    row.after(
      '<tr class="event-detail-row" data-event-id="' + eventId + '"><td colspan="8" class="p-3"><div>' +
      render_event_detail(ret.data || {}) +
      '</div></td></tr>'
    );
    row.find('.event-detail-btn')
      .text('접기')
      .removeClass('btn-outline-info')
      .addClass('btn-info');
  });
}

// 펼쳐진 모든 이벤트 상세 내용을 닫는다.
$('body').on('click', '#dispatch_log_collapse_all_btn', function() {
  $('#log_list_tbody .event-detail-row').remove();
  $('#log_list_tbody .event-detail-btn')
    .text('상세')
    .removeClass('btn-info')
    .addClass('btn-outline-info');
  update_dispatch_log_live_status();
});

// 이력 상세 및 재실행 이벤트
$('body').on('change', '.event-select-checkbox', function() {
  var eventId = String($(this).data('event-id'));
  if ($(this).is(':checked')) {
    selected_dispatch_event_ids[eventId] = true;
  } else {
    delete selected_dispatch_event_ids[eventId];
  }
  update_dispatch_event_selection_ui();
});

$('#dispatch_log_select_page').on('change', function() {
  var selected = $(this).is(':checked');
  current_log_list.forEach(function(item) {
    var eventId = String(item.id);
    if (selected) {
      selected_dispatch_event_ids[eventId] = true;
    } else {
      delete selected_dispatch_event_ids[eventId];
    }
  });
  update_dispatch_event_selection_ui();
});

$('#dispatch_log_bulk_retry_btn').on('click', function() {
  var eventIds = current_log_list
    .filter(function(item) {
      return !!selected_dispatch_event_ids[String(item.id)];
    })
    .map(function(item) {
      return item.id;
    });
  if (!eventIds.length || dispatch_event_bulk_retry_in_progress) return;

  var target = eventIds.slice(0, 10).map(function(eventId) {
    return '이벤트 #' + eventId;
  }).join(', ');
  if (eventIds.length > 10) {
    target += ' 외 ' + (eventIds.length - 10) + '개';
  }

  open_action_confirm(
    '선택 이벤트 일괄 재실행 확인',
    '선택한 GDS 변경 이벤트의 배포 그룹을 현재 설정 기준으로 다시 실행하시겠습니까?',
    target,
    '실행 중이거나 활성 배포 그룹이 없는 이벤트는 건너뛰며, 등록된 작업은 기존 Worker가 처리합니다.',
    function() {
      dispatch_event_bulk_retry_in_progress = true;
      update_dispatch_event_selection_ui();
      $.ajax({
        url: '/' + PACKAGE_NAME + '/ajax/' + MODULE_NAME + '/' + PAGE_NAME + '/command',
        type: 'POST',
        cache: false,
        data: {
          command: 'dispatch_event_retry_bulk',
          arg1: JSON.stringify({event_ids: eventIds}),
          arg2: null,
          arg3: null
        },
        dataType: 'json',
        success: function(ret) {
          if (ret.msg != null) notify(ret.msg, ret.ret);
          if (ret.modal != null) showModal(ret.modal, ret.title, false);
          if (ret.json != null) showModal(ret.json, ret.title, true);
          selected_dispatch_event_ids = {};
          load_logs(current_log_page);
          if (ret.reload) location.reload();
        },
        error: function() {
          notify(
            '일괄 재실행 요청에 실패했습니다. 서버 연결 상태를 확인하세요.',
            'danger'
          );
        },
        complete: function() {
          dispatch_event_bulk_retry_in_progress = false;
          update_dispatch_event_selection_ui();
        }
      });
    }
  );
});

$('body').on('click', '.event-detail-btn', function() {
  var button = $(this);
  var row = button.closest('tr');
  if (row.next('.event-detail-row').length) {
    row.next('.event-detail-row').remove();
    button.text('상세').removeClass('btn-info').addClass('btn-outline-info');
    update_dispatch_log_live_status();
    return;
  }
  load_event_detail(button.data('id'));
});

$('body').on('click', '.event-retry-btn', function() {
  var eventId = $(this).data('id');
  var eventItem = current_log_list.find(function(item) {
    return String(item.id) === String(eventId);
  });
  open_action_confirm(
    'GDS 변경 이벤트 재실행 확인',
    '이 이벤트에 대해 기존 실행 그룹의 배포를 다시 실행하시겠습니까?',
    eventItem ? '이벤트 #' + eventId + '\n' + (eventItem.gds_path || '') : '이벤트 #' + eventId,
    '현재 활성화된 배포 그룹과 실행 계획으로 새 작업을 등록합니다.',
    function() {
      globalSendCommandPage('dispatch_event_retry', eventId, null, null, function(ret) {
        if (ret.ret === 'success') {
          load_logs(current_log_page);
        }
      });
    }
  );
});

$('body').on('click', '.event-action-retry-btn', function() {
  var button = $(this);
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
      button.prop('disabled', true);
      $.ajax({
        url: '/' + PACKAGE_NAME + '/ajax/' + MODULE_NAME + '/' + PAGE_NAME + '/command',
        type: 'POST',
        cache: false,
        data: {
          command: 'dispatch_event_action_retry',
          arg1: JSON.stringify(payload),
          arg2: null,
          arg3: null
        },
        dataType: 'json',
        success: function(ret) {
          if (ret.msg != null) notify(ret.msg, ret.ret);
          if (ret.modal != null) showModal(ret.modal, ret.title, false);
          if (ret.json != null) showModal(ret.json, ret.title, true);

          if (ret.ret === 'success') {
            // 공통 명령 헬퍼의 ret.reload 처리로 페이지가 초기화되지 않도록
            // 현재 상세 행만 다시 조회해 펼침 상태와 페이지 컨텍스트를 유지한다.
            refresh_open_event_detail_status(payload.event_id);
          } else {
            button.prop('disabled', false);
          }
        },
        error: function() {
          button.prop('disabled', false);
          notify(
            '실행 동작 재실행 요청에 실패했습니다. 서버 연결 상태를 확인하세요.',
            'danger'
          );
        }
      });
    }
  );
});

// 이력 필터 및 페이지 이동 이벤트
$('#log_filter_form').on('submit', function(e) {
  e.preventDefault();
  load_logs(1);
});
$('#log_search_btn').on('click', function() { load_logs(1); });
$('#log_reset_btn').on('click', function() {
  $('#log_per_page').val('10');
  $('#log_order').val('desc');
  $('#log_status').val('all');
  $('#log_mode').val('all');
  $('#log_scan_mode').val('all');
  $('#log_search').val('');
  load_logs(1);
});
$('#log_order, #log_status, #log_mode, #log_scan_mode, #log_per_page').on('change', function() { load_logs(1); });

$('body').on('click', '.log-prev-btn', function() {
  if (current_log_page > 1) load_logs(current_log_page - 1);
});
$('body').on('click', '.log-next-btn', function() {
  if (current_log_page < current_log_total_pages) load_logs(current_log_page + 1);
});

function go_to_log_page(input) {
  var page = parseInt(input.val(), 10);
  if (!Number.isInteger(page) || page < 1 || page > current_log_total_pages) {
    notify('이동할 페이지는 1부터 ' + current_log_total_pages + ' 사이로 입력하세요.', 'warning');
    input.val(current_log_page);
    return;
  }
  load_logs(page);
}

$('body').on('click', '.log-page-go-btn', function() {
  go_to_log_page($(this).closest('.input-group').find('.log-page-input'));
});
$('body').on('keydown', '.log-page-input', function(e) {
  if (e.key === 'Enter') {
    e.preventDefault();
    go_to_log_page($(this));
  }
});
