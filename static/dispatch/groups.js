// -----------------------------------------------------------------------------
// 배포 그룹 및 실행 계획 렌더링
// -----------------------------------------------------------------------------
function get_preset_label(presetKey) {
  var option = DispatchDestinations.getOptions(presetKey);
  return option.label || presetKey;
}

function get_destination_operation_label(presetKey, operationValue) {
  var operations = DispatchDestinations.getOptions(presetKey).operations || [];
  if (!Array.isArray(operations) || !operations.length) {
    return '';
  }
  var operation = operations.find(function(item) {
    return item.value === operationValue;
  });
  return operation ? operation.label : (operationValue || '');
}

function load_destinations(callback) {
  globalSendCommandPage('dispatch_list', null, null, null, function(ret){
    if (ret.ret === 'success') {
      groups_cache = ret.groups || [];
      destinations_cache = ret.data || [];
      profiles_cache = ret.profiles || [];
      presets_cache = ret.presets || {};
      preset_options_cache = ret.preset_options || [];
      render_preset_options();
      render_server_profile_table();
      render_destination_table();
      if (typeof callback === 'function') callback();
    }
  });
}

function render_server_profile_table() {
  var html = '';
  if (!profiles_cache.length) {
    html = '<tr><td colspan="5" class="text-center text-muted py-3">등록된 서버 프로필이 없습니다. [+ 프로필 추가]를 눌러 생성하세요.</td></tr>';
  } else {
    profiles_cache.forEach(function(profile) {
      var usageCount = destinations_cache.filter(function(destination) {
        return Number(destination.profile_id) === Number(profile.id);
      }).length;
      var typeLabel = get_preset_label(profile.preset_key);
      html += '<tr>';
      html += '<td class="text-right">' + profile.id + '</td>';
      html += '<td>' + escapeHtml(typeLabel) + '</td>';
      html += '<td><strong>' + escapeHtml(profile.name) + '</strong>' +
        (profile.description ? '<div class="small text-muted">' + escapeHtml(profile.description) + '</div>' : '') +
        '</td>';
      html += '<td class="dispatch-col-usage">' + usageCount + '개 동작</td>';
      html += '<td class="text-right text-nowrap">';
      html += '<button class="btn btn-xs btn-outline-info mr-1 profile-edit-btn" data-id="' + profile.id + '">수정</button>';
      html += '<button class="btn btn-xs btn-outline-danger profile-del-btn" data-id="' + profile.id + '" ' +
        (usageCount ? 'disabled title="사용 중인 동작이 있어 삭제할 수 없습니다."' : '') + '>삭제</button>';
      html += '</td></tr>';
    });
  }
  $('#server_profile_list_tbody').html(html);
}

function initialize_group_toggles() {
  var toggles = $('#destination_list_tbody .group-toggle-chk');
  toggles.each(function() {
    var toggle = $(this);
    if (!toggle.parent().hasClass('toggle')) {
      toggle.bootstrapToggle();
    }
  });
}

function render_destination_table() {
  var html = '';
  if (!groups_cache.length) {
    html = '<tr><td colspan="6" class="text-center text-muted py-4">등록된 그룹이 없습니다. [+ 그룹 추가]를 눌러 생성하세요.</td></tr>';
  } else {
    groups_cache.forEach(function(groupItem){
      var destinations = groupItem.destinations || [];
      var planGroups = [];
      destinations.forEach(function(destination) {
        var order = Number(destination.sort_order || 0);
        var currentGroup = planGroups[planGroups.length - 1];
        if (!currentGroup || currentGroup.order !== order) {
          currentGroup = {order: order, destinations: []};
          planGroups.push(currentGroup);
        }
        currentGroup.destinations.push(destination);
      });
      var executionPlanHtml = planGroups.length
        ? '<div class="execution-plan-flow">' + planGroups.map(function(planGroup) {
            var destinationNames = planGroup.destinations.map(function(destination) {
              return escapeHtml(destination.name);
            });
            var segments = destinationNames.map(function(name) {
              return '<span class="execution-plan-item">' + name + '</span>';
            }).join('');
            return '<span class="execution-plan-order" title="' + destinationNames.join(', ') + '">' +
              segments + '</span>';
          }).join('') + '</div>'
        : '<span class="text-muted">등록된 실행 동작 없음</span>';
      var conditions = groupItem.conditions || {};
      var conditionGroups = conditions.groups || [];
      var count = conditionGroups.reduce(function(total, item){
        return total + ((item.conditions || []).length);
      }, 0);
      var conditionText = count
        ? '<span class="condition-count-badge">그룹<strong>' + conditionGroups.length + '</strong></span>' +
          '<span class="condition-count-badge">세부 조건<strong>' + count + '</strong></span>'
        : '<span class="text-muted">전체 이벤트</span>';
      html += '<tr>';
      html += '<td class="text-right">' + groupItem.id + '</td>';
      html += '<td><input type="checkbox" class="destination-toggle group-toggle-chk" data-toggle="toggle" data-size="xs" id="group_toggle_' + groupItem.id + '" data-id="' + groupItem.id + '" ' + (groupItem.enabled ? 'checked' : '') + '></td>';
      html += '<td><strong>' + escapeHtml(groupItem.name) + '</strong><div class="small text-muted">' + escapeHtml(groupItem.description || '') + '</div></td>';
      html += '<td>' + executionPlanHtml + '</td>';
      html += '<td>' + conditionText + '</td>';
      html += '<td class="text-right text-nowrap">';
      html += '<button class="btn btn-xs btn-outline-info mr-1 group-edit-btn" data-id="' + groupItem.id + '">수정</button>';
      html += '<button class="btn btn-xs btn-outline-danger group-del-btn" data-id="' + groupItem.id + '">삭제</button>';
      html += '</td></tr>';
    });
  }
  $('#destination_list_tbody').html(html);
  if ($('#groups').hasClass('active')) {
    initialize_group_toggles();
  }
}

$('#tab_groups').on('shown.bs.tab', function() {
  initialize_group_toggles();
});

// -----------------------------------------------------------------------------
// 그룹 조건 편집
// -----------------------------------------------------------------------------
function add_condition_row(cond, groupEl) {
  cond = cond || {field: 'gds_path', operator: 'startswith', value: ''};
  var row = $('<div class="form-row align-items-center mb-1 cond-row"></div>');
  var fieldSel = $('<select class="form-control form-control-sm col-md-3 cond-field">' +
    '<option value="mode">모드 (mode)</option><option value="scan_mode">작업 (scan_mode)</option>' +
    '<option value="gds_path">GDS 경로</option><option value="channel">전송 채널</option>' +
    '<option value="user">전송 유저</option></select>').val(cond.field || 'gds_path');
  var opSel = $('<select class="form-control form-control-sm col-md-3 cond-op">' +
    '<option value="eq">일치 (eq)</option><option value="neq">불일치 (neq)</option>' +
    '<option value="in">목록 포함 (in)</option><option value="not_in">목록 제외 (not_in)</option>' +
    '<option value="startswith">시작 일치 (startswith)</option><option value="endswith">끝 일치 (endswith)</option>' +
    '<option value="contains">포함 (contains)</option><option value="not_contains">미포함 (not_contains)</option>' +
    '<option value="regex">정규식 (regex)</option></select>').val(cond.operator || 'eq');
  var valueGroup = $('<div class="input-group col-md-6"></div>');
  var valInp = $('<input type="text" class="form-control form-control-sm cond-val" placeholder="값 입력 (in은 쉼표 구분)">').val(cond.value || '');

  valueGroup.append(valInp, $('<button type="button" class="btn btn-outline-warning btn-sm cond-del-btn">삭제</button>'));
  row.append(fieldSel, opSel, valueGroup);
  groupEl.find('.condition-rows').append(row);
}

function add_condition_group(groupData, containerSelector) {
  groupData = groupData || {};

  var groupConditions = groupData.conditions || [];
  var groupLogic = groupData.logic || 'AND';
  var groupEl = $('<div class="border rounded p-2 mb-2 condition-group"></div>');
  var header = $('<div class="d-flex justify-content-between align-items-center mb-2"></div>');
  var title = $('<div class="d-flex align-items-center"></div>');
  title.append('<strong class="small mr-2">조건 그룹</strong>');
  title.append($('<select class="form-control form-control-sm cond-group-logic dispatch-auto-width"><option value="AND">AND (모두 일치)</option><option value="OR">OR (하나라도 일치)</option></select>').val(groupLogic));
  header.append(title);
  var actions = $('<div></div>');
  actions.append('<button type="button" class="btn btn-sm btn-outline-primary mr-1 cond-group-add-btn">+ 조건 추가</button>');
  actions.append('<button type="button" class="btn btn-sm btn-outline-warning cond-group-del-btn">그룹 삭제</button>');
  header.append(actions);
  groupEl.append(header, $('<div class="condition-rows"></div>'));
  $(containerSelector || '#gr_conditions_container').append(groupEl);
  (groupConditions || []).forEach(function(condition){ add_condition_row(condition, groupEl); });
  if (!groupConditions || !groupConditions.length) add_condition_row(null, groupEl);
}

function collect_conditions(containerSelector, logicSelector) {
  var conditionGroups = [];
  $(containerSelector + ' .condition-group').each(function(){
    var groupConditions = [];
    $(this).find('.cond-row').each(function(){
      groupConditions.push({
        field: $(this).find('.cond-field').val(),
        operator: $(this).find('.cond-op').val(),
        value: $(this).find('.cond-val').val()
      });
    });
    if (groupConditions.length) {
      conditionGroups.push({
        logic: $(this).find('.cond-group-logic').val() || 'AND',
        conditions: groupConditions
      });
    }
  });
  return {logic: $(logicSelector).val() || 'OR', groups: conditionGroups};
}

function render_execution_plan(groupItem) {
  var destinations = groupItem && groupItem.destinations
    ? groupItem.destinations.slice()
    : [];
  if (draft_destinations.length) destinations = destinations.concat(draft_destinations);
  destinations.sort(function(left, right) {
    var orderDiff = Number(left.sort_order || 0) - Number(right.sort_order || 0);
    if (orderDiff) return orderDiff;
    return Number(left.id || 0) - Number(right.id || 0);
  });

  var html = '';
  if (!destinations.length) {
    html = '<div class="text-muted small py-3">등록된 실행 동작이 없습니다.</div>';
  } else {
    html = '<div class="table-responsive"><table class="table table-sm mb-0 dispatch-plan-table"><thead><tr>' +
      '<th class="dispatch-plan-order">순서</th><th class="dispatch-plan-type">유형</th>' +
      '<th class="dispatch-plan-operation">동작</th><th>이름</th>' +
      '<th class="text-right dispatch-plan-actions">작업</th></tr></thead><tbody>';
    destinations.forEach(function(destination) {
      var destinationId = destination._draft_id || destination.id;
      var order = Number(destination.sort_order == null ? 0 : destination.sort_order);
      var typeLabel = escapeHtml(get_preset_label(destination.preset_key));
      var profileLabel = destination.profile_name
        ? '<div class="small text-muted">' + escapeHtml(destination.profile_name) + '</div>'
        : '';
      var operationLabel = get_destination_operation_label(
        destination.preset_key, destination.operation,
      );
      html += '<tr><td><input type="number" min="0" max="1000000" step="1" ' +
        'class="form-control form-control-sm destination-order-input dispatch-order-input" ' +
        'data-id="' + destinationId + '" value="' + order + '"></td>';
      html += '<td>' + typeLabel + profileLabel + '</td>';
      html += '<td>' + escapeHtml(operationLabel || '-') + '</td>';
      html += '<td>' + escapeHtml(destination.name) +
        (destination.enabled ? '' : ' <span class="text-muted">(비활성)</span>') + '</td>';
      html += '<td class="text-right text-nowrap">';
      html += '<button type="button" class="btn btn-xs btn-outline-info mr-1 destination-edit-btn" ' +
        'data-id="' + destinationId + '">수정</button>';
      html += '<button type="button" class="btn btn-xs btn-outline-success mr-1 destination-test-btn" ' +
        'data-id="' + destinationId + '" ' +
        (destination._draft_id ? 'disabled title="그룹 저장 후 테스트할 수 있습니다."' : '') + '>테스트</button>';
      html += '<button type="button" class="btn btn-xs btn-outline-danger destination-delete-btn" ' +
        'data-id="' + destinationId + '">삭제</button>';
      html += '</td></tr>';
    });
    html += '</tbody></table></div>';
  }
  $('#execution_plan_container').html(html);
}

function open_group_modal(groupItem, preserveDrafts) {
  groupItem = groupItem || {};
  var pendingDrafts = preserveDrafts ? draft_destinations.slice() : [];
  $('#destinationEditor').hide();
  current_group_id = groupItem.id || null;
  draft_destinations = pendingDrafts;
  current_draft_destination_id = null;
  $('#gr_id').val(groupItem.id || '');
  $('#gr_name').val(groupItem.name || '');
  $('#gr_description').val(groupItem.description || '');
  $('#gr_enabled').bootstrapToggle(groupItem.enabled !== false ? 'on' : 'off');
  var conditions = groupItem.conditions || {logic: 'OR', groups: []};
  $('#gr_group_logic').val(conditions.logic || 'OR');
  $('#gr_conditions_container').empty();
  (conditions.groups || []).forEach(function(item){
    add_condition_group(item, '#gr_conditions_container');
  });
  render_execution_plan(groupItem);
  $('#add_group_destination_btn').prop('disabled', false);

  $('#groupModal').modal('show');
}

// -----------------------------------------------------------------------------
// 그룹 편집 이벤트
// -----------------------------------------------------------------------------
$('#add_destination_btn').on('click', function(){ open_group_modal(null); });
$('#gr_add_condition_group_btn').on('click', function(){
  add_condition_group([], '#gr_conditions_container');
});
$('body').on('click', '.cond-group-add-btn', function(){
  add_condition_row(null, $(this).closest('.condition-group'));
});
$('body').on('click', '.cond-group-del-btn', function(){ $(this).closest('.condition-group').remove(); });
$('body').on('click', '.cond-del-btn', function(){ $(this).closest('.cond-row').remove(); });

$('#save_group_btn').on('click', function(){
  var button = $(this);
  if (button.data('dispatchSubmitPending')) return;
  if ($('#destinationEditor').is(':visible')) {
    notify('열려 있는 실행 동작 설정을 먼저 저장하거나 닫으세요.', 'warning');
    return;
  }
  var payload = {
    id: $('#gr_id').val() || null,
    name: $('#gr_name').val(),
    description: $('#gr_description').val(),
    enabled: $('#gr_enabled').is(':checked'),
    conditions: collect_conditions('#gr_conditions_container', '#gr_group_logic'),
    destination_ids: $('#execution_plan_container .destination-edit-btn').map(function(){
      var id = String($(this).data('id'));
      return /^\d+$/.test(id) ? Number(id) : null;
    }).get().filter(function(id){ return id !== null; }),
    destination_orders: $('#execution_plan_container .destination-order-input').map(function(){
      var id = String($(this).data('id'));
      var rawOrder = String($(this).val() || '').trim();
      var order = rawOrder === '' ? NaN : Number(rawOrder);
      return /^\d+$/.test(id) && Number.isInteger(order)
        ? {id: Number(id), order: order}
        : null;
    }).get().filter(function(item){ return item !== null; })
  };
  if (!dispatch_begin_submit(button)) return;
  window.DispatchHistory.request('group_save', [JSON.stringify(payload)], {
    success: function(ret) {
      if (ret.ret !== 'success') {
        dispatch_end_submit(button);
        return;
      }
      current_group_id = ret.id;
      $('#gr_id').val(ret.id);
      save_pending_draft_destinations(function(saved) {
        dispatch_end_submit(button);
        load_destinations(function() {
          if (saved) {
            draft_destinations = [];
            $('#groupModal').modal('hide');
          } else {
            var groupItem = groups_cache.find(function(item) {
              return String(item.id) === String(current_group_id);
            });
            render_execution_plan(groupItem || {destinations: []});
          }
        });
      });
    },
    error: function() {
      dispatch_notify_request_error('배포 그룹 저장 요청에 실패했습니다.');
      dispatch_end_submit(button);
    }
  });
});

$('#add_group_destination_btn').on('click', function(){
  open_destination_modal(null, current_group_id);
});

$('body').on('click', '.group-edit-btn', function(){
  var groupId = $(this).data('id');
  var groupItem = groups_cache.find(function(item){ return String(item.id) === String(groupId); });
  open_group_modal(groupItem);
});

$('body').on('change', '.group-toggle-chk', function(){
  globalSendCommandPage('group_toggle', $(this).data('id'), null, null, function(){ load_destinations(); });
});

$('body').on('click', '.group-del-btn', function(){
  var groupId = $(this).data('id');
  var groupItem = groups_cache.find(function(item){ return String(item.id) === String(groupId); });
  open_action_confirm(
    '배포 그룹 삭제 확인',
    '이 그룹과 내부에 등록된 모든 실행 동작을 삭제하시겠습니까?',
    groupItem ? groupItem.name : '그룹 ID: ' + groupId,
    '삭제한 그룹과 배포 설정은 복구할 수 없습니다.',
    function(){
      globalSendCommandPage('group_delete', groupId, null, null, function(ret){
        if (ret.ret === 'success') load_destinations();
      });
    }
  );
});
