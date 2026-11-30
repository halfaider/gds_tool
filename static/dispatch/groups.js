// -----------------------------------------------------------------------------
// 배포 그룹 및 단계 렌더링
// -----------------------------------------------------------------------------
function get_server_type_label(serverType) {
  var option = preset_options_cache.find(function(item) {
    return item.server_type === serverType;
  });
  return option ? option.label : serverType;
}

function load_destinations(callback) {
  globalSendCommandPage('dispatch_list', null, null, null, function(ret){
    if (ret.ret === 'success') {
      groups_cache = ret.groups || [];
      destinations_cache = ret.data || [];
      presets_cache = ret.presets || {};
      preset_options_cache = ret.preset_options || [];
      render_server_type_options();
      render_destination_table();
      if (typeof callback === 'function') callback();
    }
  });
}

function render_destination_table() {
  var html = '';
  if (!groups_cache.length) {
    html = '<tr><td colspan="6" class="text-center text-muted py-4">등록된 그룹이 없습니다. [+ 그룹 추가]를 눌러 생성하세요.</td></tr>';
  } else {
    groups_cache.forEach(function(groupItem){
      var steps = groupItem.destinations || [];
      var stepHtml = steps.length
        ? '<div class="destination-step-flow">' + steps.map(function(step, index) {
            return '<span class="destination-step-badge" title="' + escapeHtml(step.name) + '">' +
              '<span class="destination-step-number">' + (index + 1) + '</span>' +
              escapeHtml(step.name) +
              '</span>';
          }).join('<span class="destination-step-connector"></span>') + '</div>'
        : '<span class="text-muted">등록된 단계 없음</span>';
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
      html += '<td>' + stepHtml + '</td>';
      html += '<td>' + conditionText + '</td>';
      html += '<td class="text-right text-nowrap">';
      html += '<button class="btn btn-xs btn-outline-info mr-1 group-edit-btn" data-id="' + groupItem.id + '">수정</button>';
      html += '<button class="btn btn-xs btn-outline-danger group-del-btn" data-id="' + groupItem.id + '">삭제</button>';
      html += '</td></tr>';
    });
  }
  $('#destination_list_tbody').html(html);
  $('#destination_list_tbody .group-toggle-chk').bootstrapToggle();
}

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
  title.append($('<select class="form-control form-control-sm cond-group-logic" style="width:auto;"><option value="AND">AND (모두 일치)</option><option value="OR">OR (하나라도 일치)</option></select>').val(groupLogic));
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

function render_group_steps(groupItem) {
  var steps = groupItem && groupItem.destinations ? groupItem.destinations.slice() : [];
  if (draft_destinations.length) steps = steps.concat(draft_destinations);
  var html = '';
  if (!steps.length) {
    html = '<div class="text-muted small py-3">실행 단계가 없습니다.</div>';
  } else {
    html = '<div class="table-responsive"><table class="table table-sm mb-0"><thead><tr><th style="width:55px;">순서</th><th style="width:110px;">유형</th><th>이름</th><th class="text-right">작업</th></tr></thead><tbody>';
    steps.forEach(function(step, index){
      var label = escapeHtml(get_server_type_label(step.server_type));
      html += '<tr><td class="text-right">' + (index + 1) + '</td><td>' + label + '</td><td>' +
        escapeHtml(step.name) + (step.enabled ? '' : ' <span class="text-muted">(비활성)</span>') + '</td><td class="text-right text-nowrap">';
      var stepId = step._draft_id || step.id;
      var draftIndex = step._draft_id
        ? draft_destinations.findIndex(function(item){ return item._draft_id === step._draft_id; })
        : -1;
      var isDraft = draftIndex >= 0;
      var savedSteps = groupItem && groupItem.destinations ? groupItem.destinations : [];
      var disableUp = isDraft ? draftIndex === 0 : index === 0;
      html += '<button type="button" class="btn btn-xs ' + (disableUp ? 'btn-outline-secondary' : 'btn-outline-primary') + ' mr-1 step-up-btn" data-id="' + stepId + '" ' + (disableUp ? 'disabled' : '') + '>↑</button>';
      var disableDown = isDraft
        ? draftIndex === draft_destinations.length - 1
        : index === savedSteps.length - 1;
      html += '<button type="button" class="btn btn-xs ' + (disableDown ? 'btn-outline-secondary' : 'btn-outline-primary') + ' mr-1 step-down-btn" data-id="' + stepId + '" ' + (disableDown ? 'disabled' : '') + '>↓</button>';
      html += '<button type="button" class="btn btn-xs btn-outline-info mr-1 step-edit-btn" data-id="' + stepId + '">수정</button>';
      html += '<button type="button" class="btn btn-xs btn-outline-success mr-1 destination-test-btn" data-id="' + stepId + '" ' + (step._draft_id ? 'disabled title="그룹 저장 후 테스트할 수 있습니다."' : '') + '>테스트</button>';
      html += '<button type="button" class="btn btn-xs btn-outline-danger step-del-btn" data-id="' + stepId + '">삭제</button>';
      html += '</td></tr>';
    });
    html += '</tbody></table></div>';
  }
  $('#group_steps_container').html(html);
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
  render_group_steps(groupItem);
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
  if ($('#destinationEditor').is(':visible')) {
    notify('열려 있는 배포 단계 설정을 먼저 저장하거나 닫으세요.', 'warning');
    return;
  }
  var payload = {
    id: $('#gr_id').val() || null,
    name: $('#gr_name').val(),
    description: $('#gr_description').val(),
    enabled: $('#gr_enabled').is(':checked'),
    conditions: collect_conditions('#gr_conditions_container', '#gr_group_logic'),
    destination_ids: $('#group_steps_container .step-edit-btn').map(function(){
      var id = String($(this).data('id'));
      return /^\d+$/.test(id) ? Number(id) : null;
    }).get().filter(function(id){ return id !== null; })
  };
  globalSendCommandPage('group_save', JSON.stringify(payload), null, null, function(ret){
    if (ret.ret === 'success') {
      current_group_id = ret.id;
      $('#gr_id').val(ret.id);
      save_pending_draft_destinations(function(saved){
        load_destinations(function(){
          if (saved) {
            draft_destinations = [];
            $('#groupModal').modal('hide');
          } else {
            var groupItem = groups_cache.find(function(item){
              return String(item.id) === String(current_group_id);
            });
            render_group_steps(groupItem || {destinations: []});
          }
        });
      });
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
    '이 그룹과 내부에 등록된 모든 실행 단계를 삭제하시겠습니까?',
    groupItem ? groupItem.name : '그룹 ID: ' + groupId,
    '삭제한 그룹과 배포 설정은 복구할 수 없습니다.',
    function(){
      globalSendCommandPage('group_delete', groupId, null, null, function(ret){
        if (ret.ret === 'success') load_destinations();
      });
    }
  );
});
