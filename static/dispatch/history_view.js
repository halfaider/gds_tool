// -----------------------------------------------------------------------------
// Dispatch History 화면 렌더링
// -----------------------------------------------------------------------------
(function(history, $) {
  'use strict';

  var view = {};

  function focusWithoutScroll(element) {
    if (!element) return;
    try {
      element.focus({preventScroll: true});
    } catch (error) {
      element.focus();
    }
  }

  function captureDetailFocus(detailRow) {
    var active = document.activeElement;
    if (!active || !$.contains(detailRow[0], active)) return null;

    var button = $(active);
    if (button.hasClass('event-action-retry-btn')) {
      return {
        type: 'action',
        eventId: button.data('event-id'),
        jobId: button.data('job-id'),
        groupId: button.data('group-id'),
        destinationId: button.data('destination-id')
      };
    }
    if (active.tagName && active.tagName.toLowerCase() === 'summary') {
      return {
        type: 'summary',
        index: detailRow.find('summary').index(active)
      };
    }
    return null;
  }

  function restoreDetailToggleFocus(detailRow) {
    focusWithoutScroll(detailRow.prev('.event-log-row').find('.event-detail-btn')[0]);
  }

  function restoreDetailFocus(detailRow, focus) {
    if (!focus) return;

    if (focus.type === 'action') {
      var button = detailRow.find('.event-action-retry-btn').filter(function() {
        var item = $(this);
        return String(item.data('event-id')) === String(focus.eventId) &&
          String(item.data('job-id')) === String(focus.jobId) &&
          String(item.data('group-id')) === String(focus.groupId) &&
          String(item.data('destination-id')) === String(focus.destinationId);
      }).first();
      if (button.length && !button.prop('disabled')) {
        focusWithoutScroll(button[0]);
      } else {
        restoreDetailToggleFocus(detailRow);
      }
    } else if (focus.type === 'summary') {
      var summary = detailRow.find('summary').eq(focus.index);
      if (summary.length) {
        focusWithoutScroll(summary[0]);
      } else {
        restoreDetailToggleFocus(detailRow);
      }
    }
  }

  function captureRowFocus(row) {
    var active = document.activeElement;
    if (!active || !$.contains(row[0], active)) return null;

    var target = $(active);
    if (target.hasClass('event-detail-btn')) return 'detail';
    if (target.hasClass('event-retry-btn')) return 'retry';
    if (target.hasClass('event-select-checkbox')) return 'select';
    return null;
  }

  function restoreRowFocus(row, type) {
    if (!row || !row.length || !type) return;
    var selector = {
      detail: '.event-detail-btn',
      retry: '.event-retry-btn',
      select: '.event-select-checkbox'
    }[type];
    if (selector) focusWithoutScroll(row.find(selector)[0]);
  }

  function renderSummary(item) {
    var counts = item.counts || {};
    var statusItems = [
      ['success', '성공', 'success'],
      ['failed', '실패', 'failed'],
      ['running', '전송 중', 'running'],
      ['pending', '대기', 'pending'],
      ['skipped', '미실행', 'muted']
    ];
    var summary = statusItems
      .filter(function(status) {
        return Number(counts[status[0]]) > 0;
      })
      .map(function(status) {
        return '<span class="log-status-item log-status-' + status[2] + '">' +
          escapeHtml(status[1]) + ' ' + escapeHtml(String(counts[status[0]])) +
          '</span>';
      });

    return summary.length
      ? '<span class="log-status-group">' + summary.join('') + '</span>'
      : '<span class="text-muted">실행 없음</span>';
  }

  function renderRow(item) {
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
    html += '<td class="text-nowrap">' + renderSummary(item) + '</td>';
    html += '<td class="text-break dispatch-log-path" title="' + escapeHtml(item.gds_path || '') + '">' + escapeHtml(item.gds_path || '-') + '</td>';
    html += '<td class="text-right text-nowrap">';
    html += '<button type="button" class="btn btn-xs btn-outline-info mr-1 event-detail-btn" data-id="' + item.id + '">상세</button>';
    html += '<button type="button" class="btn btn-xs btn-outline-warning mr-1 dispatch-history-action event-retry-btn" data-id="' + item.id + '">재실행</button>';
    return html + '</td></tr>';
  }

  function renderDetailPayload(label, value) {
    if (!value) return '';
    return '<details class="small mt-1"><summary>' + label +
      '</summary><pre class="border rounded event-detail-body p-2 mt-1 mb-1">' +
      escapeHtml(value) + '</pre></details>';
  }

  function renderActionDetail(detail) {
    var html = '<tr class="event-detail-extra-row"><td colspan="4">';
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
    if (detail.request_body) html += renderDetailPayload('요청 본문', detail.request_body);
    if (detail.response_data) html += renderDetailPayload('응답 본문', detail.response_data);
    if (detail.error_message) {
      html += '<div class="small text-danger mt-1"><strong>오류:</strong> ' + escapeHtml(detail.error_message) + '</div>';
    }
    return html + '</td></tr>';
  }

  function renderActionRow(
    action, eventData, groupItem, actionIndex, activeGroupIds
  ) {
    var groupRunning = activeGroupIds[String(groupItem.group_id)] ||
      ['PENDING', 'RUNNING'].includes(groupItem.job_status);
    var html = '<tr class="event-detail-action-row" data-action-index="' + actionIndex + '">';
    html += '<td>' + escapeHtml(action.destination_name || ('배포 #' + action.destination_id)) + '</td>';
    html += '<td>' + escapeHtml(action.server_type || '이전 이력') + '</td>';
    html += '<td class="event-detail-action-status">' + (
      action.retry_state
        ? history.view.retryBadge(action.retry_state)
        : history.view.statusBadge(action.status)
    ) + '</td>';
    html += '<td class="text-right text-nowrap">';
    html += '<button type="button" class="btn btn-xs ' +
      (groupRunning ? 'btn-secondary' : 'btn-outline-warning') +
      ' dispatch-history-action event-action-retry-btn"' +
      ' data-event-id="' + eventData.id + '"' +
      ' data-job-id="' + (groupItem.job_id || '') + '"' +
      ' data-group-id="' + (groupItem.group_id || '') + '"' +
      ' data-destination-id="' + (action.destination_id || '') + '"' +
      (groupRunning ? ' disabled title="그룹 작업이 실행 중이거나 대기 중입니다."' : ' title="이 동작 재실행"') +
      '>이 동작 재실행</button></td></tr>';

    (action.details || []).forEach(function(detail) {
      html += renderActionDetail(detail);
    });
    return html;
  }

  function renderGroup(groupItem, eventData, groupIndex, activeGroupIds) {
    var html = '<div class="card event-detail-group" data-group-index="' + groupIndex + '">';
    html += '<div class="card-header py-2 d-flex justify-content-between align-items-center">';
    html += '<div><strong>' + escapeHtml(groupItem.group_name || ('그룹 #' + groupItem.group_id)) + '</strong> ';
    html += '<span class="event-detail-group-status">' +
      history.view.statusBadge(groupItem.status || groupItem.job_status || 'NOT_RUN') +
      '</span>';
    if (groupItem.job_id) html += '<span class="small text-muted ml-2">작업 #' + groupItem.job_id + '</span>';
    html += '</div></div><div class="card-body p-2">';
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
        html += renderActionRow(
          action, eventData, groupItem, actionIndex, activeGroupIds
        );
      });
      html += '</tbody></table></div>';
    }
    return html + '</div></div>';
  }

  function renderDetail(eventData) {
    var groups = eventData.groups || [];
    if (!groups.length) {
      return '<div class="text-muted text-center py-4">실행된 배포 그룹이 없습니다.</div>';
    }

    var activeGroupIds = {};
    groups.forEach(function(groupItem) {
      if (
        groupItem.group_id != null &&
        ['PENDING', 'RUNNING'].includes(groupItem.job_status)
      ) {
        activeGroupIds[String(groupItem.group_id)] = true;
      }
    });

    return groups.map(function(groupItem, groupIndex) {
      return renderGroup(groupItem, eventData, groupIndex, activeGroupIds);
    }).join('');
  }

  function createDetailRow(eventId, eventData) {
    return $(
      '<tr class="event-detail-row" data-event-id="' + eventId +
      '"><td colspan="8" class="p-3"><div>' + renderDetail(eventData) +
      '</div></td></tr>'
    );
  }

  view.statusBadge = function(status) {
    var labels = {
      PENDING: '대기', RUNNING: '전송 중', SUCCESS: '성공',
      PARTIAL: '일부 실패', FAILED: '실패', FAIL: '실패',
      TIMEOUT: '시간 초과', NETWORK_ERROR: '네트워크 오류',
      ERROR: '오류', NOT_RUN: '미실행'
    };
    var classes = {
      PENDING: 'secondary', RUNNING: 'info', SUCCESS: 'success',
      PARTIAL: 'warning', FAILED: 'danger', FAIL: 'danger',
      TIMEOUT: 'warning', NETWORK_ERROR: 'warning',
      ERROR: 'danger', NOT_RUN: 'light'
    };
    return '<span class="badge badge-' + (classes[status] || 'dark') + '">' +
      escapeHtml(labels[status] || status || '알 수 없음') + '</span>';
  };

  view.retryBadge = function(status) {
    var labels = {WAITING: '재시도 대기', RUNNING: '재시도 중'};
    var classes = {WAITING: 'secondary', RUNNING: 'info'};
    return '<span class="badge badge-' + (classes[status] || 'dark') + '">' +
      escapeHtml(labels[status] || status || '알 수 없음') + '</span>';
  };

  function captureTableState(tbody, scrollTop) {
    var anchorRow = tbody.find('.event-log-row').filter(function() {
      var row = $(this);
      var offset = row.offset();
      return offset && offset.top + row.outerHeight() > scrollTop;
    }).first();
    var state = {
      anchor: anchorRow.length ? {
        eventId: String(anchorRow.data('event-id')),
        offset: anchorRow.offset().top - scrollTop
      } : null,
      details: {},
      focus: null
    };
    var active = document.activeElement;

    tbody.find('.event-detail-row').each(function() {
      var row = $(this);
      var eventId = String(row.data('event-id'));
      var detailFocus = captureDetailFocus(row);
      state.details[eventId] = {row: row.detach(), focus: detailFocus};
      if (active && $.contains(row[0], active)) {
        state.focus = {eventId: eventId, detail: detailFocus};
      }
    });

    var activeRow = active ? $(active).closest('.event-log-row') : $();
    if (activeRow.length) {
      state.focus = {
        eventId: String(activeRow.data('event-id')),
        row: captureRowFocus(activeRow)
      };
    }
    return state;
  }

  function restoreTableState(tbody, state, scrollTop) {
    if (state.focus) {
      var targetRow = tbody.find('.event-log-row').filter(function() {
        return String($(this).data('event-id')) === state.focus.eventId;
      }).first();
      if (state.focus.detail) {
        restoreDetailFocus(targetRow.next('.event-detail-row'), state.focus.detail);
      } else {
        restoreRowFocus(targetRow, state.focus.row);
      }
    }

    var anchorRow = state.anchor && tbody.find('.event-log-row').filter(function() {
      return String($(this).data('event-id')) === state.anchor.eventId;
    }).first();
    $(window).scrollTop(
      anchorRow && anchorRow.length
        ? anchorRow.offset().top - state.anchor.offset
        : scrollTop
    );
  }

  view.renderLogTable = function(items, selectedIds) {
    var scrollTop = $(window).scrollTop();
    var tbody = $('#log_list_tbody');
    var tableState = captureTableState(tbody, scrollTop);
    var html = items.length
      ? items.map(renderRow).join('')
      : '<tr class="dispatch-log-empty-row"><td colspan="8" class="text-center text-muted py-4">GDS 변경 이력이 없습니다.</td></tr>';
    tbody.html(html);

    items.forEach(function(item) {
      var eventId = String(item.id);
      var eventRow = tbody.find('.event-log-row').filter(function() {
        return String($(this).data('event-id')) === eventId;
      }).first();
      var detail = tableState.details[eventId];
      if (!eventRow.length) return;

      eventRow.find('.event-select-checkbox').prop(
        'checked', !!selectedIds[eventId]
      );
      if (detail) {
        eventRow.after(detail.row);
        eventRow.find('.event-detail-btn')
          .text('접기')
          .removeClass('btn-outline-info')
          .addClass('btn-info');
      }
    });

    restoreTableState(tbody, tableState, scrollTop);
  };

  view.updateLogRow = function(eventData) {
    var eventId = String(eventData.id);
    var eventRow = $('#log_list_tbody .event-log-row').filter(function() {
      return String($(this).data('event-id')) === eventId;
    }).first();
    if (!eventRow.length) return false;

    var item = history.state.items.find(function(row) {
      return String(row.id) === eventId;
    });
    if (!item) return false;

    item.status = eventData.status;
    item.counts = eventData.counts || item.counts;
    eventRow.children('td').eq(5).html(renderSummary(item));
    return true;
  };

  view.addLogRows = function(items, selectedIds) {
    var existingIds = {};
    history.state.items.forEach(function(item) {
      existingIds[String(item.id)] = true;
    });
    var addedItems = (items || []).filter(function(item) {
      var eventId = String(item.id);
      if (existingIds[eventId]) return false;
      existingIds[eventId] = true;
      return true;
    }).sort(function(left, right) {
      return Number(right.id) - Number(left.id);
    });
    if (!addedItems.length) return 0;

    var tbody = $('#log_list_tbody');
    var scrollTop = $(window).scrollTop();
    var anchor = tbody.find('.event-log-row').filter(function() {
      var row = $(this);
      var offset = row.offset();
      return offset && offset.top + row.outerHeight() > scrollTop;
    }).first();
    var anchorState = anchor.length ? {
      eventId: String(anchor.data('event-id')),
      offset: anchor.offset().top - scrollTop
    } : null;

    tbody.find('.dispatch-log-empty-row').remove();
    tbody.prepend(addedItems.map(renderRow).join(''));
    addedItems.forEach(function(item) {
      var eventId = String(item.id);
      tbody.find('.event-log-row').filter(function() {
        return String($(this).data('event-id')) === eventId;
      }).find('.event-select-checkbox').prop(
        'checked', !!selectedIds[eventId]
      );
    });
    history.state.items = addedItems.concat(history.state.items);

    if (anchorState) {
      var anchorRow = tbody.find('.event-log-row').filter(function() {
        return String($(this).data('event-id')) === anchorState.eventId;
      }).first();
      if (anchorRow.length) {
        $(window).scrollTop(anchorRow.offset().top - anchorState.offset);
      }
    }
    return addedItems.length;
  };

  view.hasOpenDetails = function() {
    return $('#log_list_tbody .event-detail-row').length > 0;
  };

  view.isDetailOpen = function(eventId) {
    return $('#log_list_tbody .event-detail-row').filter(function() {
      return String($(this).data('event-id')) === String(eventId);
    }).length > 0;
  };

  view.getOpenDetailIds = function() {
    return $('#log_list_tbody .event-detail-row').map(function() {
      return String($(this).data('event-id'));
    }).get();
  };

  view.showLoadingDetail = function(eventId) {
    var eventKey = String(eventId);
    var eventRow = $('#log_list_tbody .event-log-row').filter(function() {
      return String($(this).data('event-id')) === eventKey;
    }).first();
    if (!eventRow.length || view.isDetailOpen(eventKey)) return;

    eventRow.after(
      '<tr class="event-detail-row" data-event-id="' + eventKey +
      '"><td colspan="8" class="p-3"><div class="text-muted small">상세 내역을 불러오는 중...</div></td></tr>'
    );
    eventRow.find('.event-detail-btn')
      .text('접기')
      .removeClass('btn-outline-info')
      .addClass('btn-info');
  };

  function captureDetailState(detailRow) {
    return {
      openDetails: detailRow.find('details').map(function() {
        return $(this).prop('open');
      }).get(),
      bodyScrolls: detailRow.find('.event-detail-body').map(function() {
        return $(this).scrollTop();
      }).get(),
      focus: captureDetailFocus(detailRow)
    };
  }

  function restoreDetailState(detailRow, savedState) {
    detailRow.find('details').each(function(index) {
      if (savedState.openDetails[index]) $(this).prop('open', true);
    });
    detailRow.find('.event-detail-body').each(function(index) {
      $(this).scrollTop(savedState.bodyScrolls[index] || 0);
    });
    restoreDetailFocus(detailRow, savedState.focus);
  }

  function updateEventSummary(eventRow, eventData) {
    var item = history.state.items.find(function(row) {
      return String(row.id) === String(eventData.id);
    });
    if (!item || !eventData.counts) return;

    item.status = eventData.status;
    item.counts = eventData.counts;
    eventRow.children('td').eq(5).html(renderSummary(item));
  }

  view.showDetail = function(eventId, eventData) {
    var eventKey = String(eventId);
    var eventRow = $('#log_list_tbody .event-log-row').filter(function() {
      return String($(this).data('event-id')) === eventKey;
    }).first();
    if (!eventRow.length) return;

    var scrollTop = $(window).scrollTop();
    var detailRow = eventRow.next('.event-detail-row');
    var savedState = detailRow.length ? captureDetailState(detailRow) : null;

    if (!detailRow.length) {
      detailRow = createDetailRow(eventId, eventData);
      eventRow.after(detailRow);
    } else {
      detailRow.children('td').children('div').first().html(renderDetail(eventData));
      restoreDetailState(detailRow, savedState);
    }

    eventRow.find('.event-detail-btn')
      .text('접기')
      .removeClass('btn-outline-info')
      .addClass('btn-info');
    updateEventSummary(eventRow, eventData);
    $(window).scrollTop(scrollTop);
  };

  view.closeDetail = function(eventId) {
    var eventKey = String(eventId);
    delete history.state.detailRequests[eventKey];
    var eventRow = $('#log_list_tbody .event-log-row').filter(function() {
      return String($(this).data('event-id')) === eventKey;
    }).first();
    if (!eventRow.length) return;

    eventRow.next('.event-detail-row').remove();
    eventRow.find('.event-detail-btn')
      .text('상세')
      .removeClass('btn-info')
      .addClass('btn-outline-info');
  };

  view.collapseAll = function() {
    view.getOpenDetailIds().forEach(function(eventId) {
      delete history.state.detailRequests[eventId];
    });
    $('#log_list_tbody .event-detail-row').remove();
    $('#log_list_tbody .event-detail-btn')
      .text('상세')
      .removeClass('btn-info')
      .addClass('btn-outline-info');
  };

  view.toggleDetail = function(eventId, loadDetail) {
    if (view.isDetailOpen(eventId)) {
      view.closeDetail(eventId);
      return false;
    }
    loadDetail(eventId);
    return true;
  };

  history.view = view;
})(window.DispatchHistory, jQuery);
