// -----------------------------------------------------------------------------
// 배포 단계 편집 및 저장
// -----------------------------------------------------------------------------
function format_destination_path_rule(rule) {
  if (!rule || typeof rule !== 'object' || Array.isArray(rule)) return '';
  return (rule.from || '') + '|' + (rule.to || '');
}

function render_server_type_options(selectedType) {
  var select = $('#destination_server_type');
  var selected = selectedType || select.val() || 'webhook';

  select.empty();
  preset_options_cache.forEach(function(option) {
    $('<option>')
      .val(option.server_type)
      .text(option.label || option.server_type)
      .appendTo(select);
  });
  if (!preset_options_cache.some(function(option) {
    return option.server_type === selected;
  })) {
    $('<option>').val(selected).text(selected + ' (프리셋 없음)').appendTo(select);
  }
  select.val(selected);
}

function open_destination_modal(destination, groupId) {
  destination = destination || {};
  var selectedGroupId = groupId || destination.group_id || current_group_id;
  var serverType = destination.server_type || 'webhook';
  var typeOptions = DispatchDestinations.getOptions(serverType);
  var serverPreset = presets_cache[serverType] || {};
  var isNew = !destination.id && !destination._draft_id;

  current_draft_destination_id = destination._draft_id || null;
  $('#destination_id').val(current_draft_destination_id ? '' : (destination.id || ''));
  $('#destination_group_id').val(selectedGroupId || '');
  render_server_type_options(serverType);
  $('#destination_name').val(destination.name || '');
  $('#destination_enabled').bootstrapToggle(destination.enabled !== false ? 'on' : 'off');
  $('#destination_description').val(destination.description || '');
  var rulesText = (destination.path_rules || []).map(
    format_destination_path_rule,
  ).join('\n');
  $('#destination_path_rules').val(rulesText);
  $('#destination_method').val(destination.method || 'POST');
  $('#destination_url_template').val(destination.url_template || '');
  $('#destination_headers_template').val(destination.headers_template || '');
  $('#destination_params_template').val(destination.params_template || '');
  $('#destination_body_type').val(destination.body_type || 'json');
  $('#destination_body_template').val(destination.body_template || '');
  $('#destination_timeout').val(
    destination.timeout == null ? typeOptions.default_timeout : destination.timeout
  );
  $('#destination_verify_ssl').bootstrapToggle(destination.verify_ssl !== false ? 'on' : 'off');
  $('#destination_rate_limit_count').val(
    destination.rate_limit_count == null
      ? (serverPreset.rate_limit_count == null ? 2 : serverPreset.rate_limit_count)
      : destination.rate_limit_count
  );
  $('#destination_rate_limit_period').val(
    destination.rate_limit_period || serverPreset.rate_limit_period || 1
  );

  var serverConfig = destination.server_config || {};
  var requestSettings = serverConfig.request_settings || {};
  if (Object.keys(requestSettings).length) {
    $('#destination_headers_template').val(
      requestSettings.headers_template || destination.headers_template || ''
    );
    $('#destination_params_template').val(
      requestSettings.params_template || destination.params_template || ''
    );
    $('#destination_body_template').val(
      requestSettings.body_template || destination.body_template || ''
    );
  }

  var bufferConfig = serverConfig.buffer || destination.buffer || {};
  $('#destination_buffer_strategy').val(
    bufferConfig.strategy || typeOptions.default_buffer_strategy
  );
  $('#destination_buffer_interval').val(
    bufferConfig.interval == null
      ? typeOptions.default_buffer_interval
      : bufferConfig.interval
  );
  var connection = serverConfig.connection || {};
  $('#destination_url_template').val(
    connection.url || destination.url_template || ''
  );

  var destinationImplementation = DispatchDestinations.resolve(serverType);
  destinationImplementation.load(destination, serverPreset);
  if (isNew) {
    apply_destination_preset(serverType);
  } else {
    destinationImplementation.updateFields();
  }

  $('#destinationEditorTitle').text(
    destination.id || current_draft_destination_id
      ? '배포 단계 수정'
      : '배포 단계 추가'
  );
  $('#destinationEditor').show();
  $('#destinationEditor')[0].scrollIntoView({
    behavior: 'smooth',
    block: 'nearest'
  });
}

function apply_destination_preset(serverType) {
  var preset = presets_cache[serverType] || {};
  var typeOptions = DispatchDestinations.getOptions(serverType);
  $('#destination_method').val(preset.method || 'POST');
  $('#destination_url_template').val(preset.url_template || '');
  $('#destination_headers_template').val(preset.headers_template || '');
  $('#destination_params_template').val(preset.params_template || '');
  $('#destination_body_type').val(preset.body_type || 'json');
  $('#destination_body_template').val(preset.body_template || '');
  $('#destination_timeout').val(
    preset.timeout == null ? typeOptions.default_timeout : preset.timeout
  );
  $('#destination_rate_limit_count').val(
    preset.rate_limit_count == null ? 2 : preset.rate_limit_count
  );
  $('#destination_rate_limit_period').val(preset.rate_limit_period || 1);

  var buffer = preset.buffer || {};
  $('#destination_buffer_strategy').val(
    buffer.strategy || typeOptions.default_buffer_strategy
  );
  $('#destination_buffer_interval').val(
    buffer.interval == null
      ? (preset.buffer_interval == null
        ? typeOptions.default_buffer_interval
        : preset.buffer_interval)
      : buffer.interval
  );
  var pathRules = Array.isArray(preset.path_rules) ? preset.path_rules : [];
  $('#destination_path_rules').val(
    pathRules.map(format_destination_path_rule).join('\n')
  );

  var destinationImplementation = DispatchDestinations.resolve(serverType);
  destinationImplementation.applyPreset(preset);
  destinationImplementation.updateFields();
}

function collect_destination_path_rules() {
  return $('#destination_path_rules').val().split('\n').reduce(function(rules, line) {
    line = line.trim();
    if (!line || line.indexOf('|') === -1) return rules;

    var parts = line.split('|');
    rules.push({
      from: parts[0].trim(),
      to: parts.slice(1).join('|').trim()
    });
    return rules;
  }, []);
}

function build_destination_server_config(typeSettings) {
  var settings = typeSettings || {};
  return {
    connection: {
      url: $('#destination_url_template').val()
    },
    options: settings.options || {}
  };
}

function save_pending_draft_destinations(callback) {
  if (!current_group_id || !draft_destinations.length) {
    if (typeof callback === 'function') callback(true);
    return;
  }

  var step = draft_destinations[0];
  var payload = $.extend({}, step, {
    id: null,
    group_id: current_group_id
  });
  delete payload._draft_id;

  globalSendCommandPage('dispatch_save', JSON.stringify(payload), null, null, function(ret){
    if (ret.ret === 'success') {
      draft_destinations.shift();
      save_pending_draft_destinations(callback);
      return;
    }
    notify(
      ret.msg || '배포 단계 저장에 실패했습니다.',
      ret.ret === 'warning' ? 'warning' : 'danger'
    );
    if (typeof callback === 'function') callback(false);
  });
}

function reopen_current_group() {
  if (!current_group_id) return;
  load_destinations(function(){
    var groupItem = groups_cache.find(function(item){
      return String(item.id) === String(current_group_id);
    });
    if (groupItem) render_group_steps(groupItem);
  });
}

// -----------------------------------------------------------------------------
// 단계 편집 이벤트
// -----------------------------------------------------------------------------
$('#destination_server_type').on('change', function() {
  apply_destination_preset($(this).val());
});

$('#save_destination_btn').on('click', function() {
  var serverType = $('#destination_server_type').val();
  var destinationImplementation = DispatchDestinations.resolve(serverType);
  if (!destinationImplementation.validate()) return;

  var typeSettings = destinationImplementation.collect() || {};
  var preset = presets_cache[serverType] || {};
  var payload = {
    id: $('#destination_id').val() || null,
    group_id: $('#destination_group_id').val(),
    enabled: $('#destination_enabled').is(':checked'),
    name: $('#destination_name').val(),
    server_type: serverType,
    description: $('#destination_description').val(),
    path_rules: collect_destination_path_rules(),
    method: $('#destination_method').val(),
    url_template: $('#destination_url_template').val(),
    headers_template: $('#destination_headers_template').val(),
    params_template: $('#destination_params_template').val(),
    body_type: $('#destination_body_type').val(),
    body_template: $('#destination_body_template').val(),
    timeout: parseInt(
      $('#destination_timeout').val() ||
      String(preset.timeout == null ? DispatchDestinations.getOptions(serverType).default_timeout : preset.timeout),
      10
    ),
    verify_ssl: $('#destination_verify_ssl').is(':checked'),
    buffer: {
      strategy: $('#destination_buffer_strategy').val() || 'batch',
      interval: parseFloat($('#destination_buffer_interval').val() || '0')
    },
    rate_limit_count: parseInt($('#destination_rate_limit_count').val() || '0', 10),
    rate_limit_period: parseInt($('#destination_rate_limit_period').val() || '1', 10),
    request_settings: collect_request_settings(),
    server_config: build_destination_server_config(typeSettings)
  };

  if (!current_group_id || current_draft_destination_id || (draft_destinations.length && !payload.id)) {
    var draft = $.extend({}, payload);
    if (current_draft_destination_id) {
      draft._draft_id = current_draft_destination_id;
      var draftIndex = draft_destinations.findIndex(function(item) {
        return item._draft_id === current_draft_destination_id;
      });
      if (draftIndex >= 0) draft_destinations[draftIndex] = draft;
    } else {
      draft._draft_id = 'draft_' + (++draft_destination_seq);
      draft_destinations.push(draft);
    }
    current_draft_destination_id = null;
    $('#destinationEditor').hide();
    var groupItem = groups_cache.find(function(item) {
      return String(item.id) === String(current_group_id);
    });
    render_group_steps(groupItem || {destinations: []});
    return;
  }

  globalSendCommandPage('dispatch_save', JSON.stringify(payload), null, null, function(ret) {
    if (ret.ret === 'success') {
      $('#destinationEditor').hide();
      load_destinations(function() {
        var groupItem = groups_cache.find(function(item) {
          return String(item.id) === String(current_group_id);
        });
        if (groupItem) render_group_steps(groupItem);
      });
    }
  });
});

$('body').on('click', '.step-edit-btn', function(){
  var destinationId = String($(this).data('id'));
  var step = destinations_cache.find(function(item){ return String(item.id) === destinationId; });
  if (!step) {
    step = draft_destinations.find(function(item){ return item._draft_id === destinationId; });
  }
  open_destination_modal(step, current_group_id);
});

function reorder_group_steps(destinationId, direction) {
  var draftIndex = draft_destinations.findIndex(function(item){ return item._draft_id === String(destinationId); });
  if (draftIndex >= 0) {
    var draftNextIndex = draftIndex + direction;
    if (draftNextIndex < 0 || draftNextIndex >= draft_destinations.length) return;
    var draftTemp = draft_destinations[draftIndex];
    draft_destinations[draftIndex] = draft_destinations[draftNextIndex];
    draft_destinations[draftNextIndex] = draftTemp;
    var existingGroup = groups_cache.find(function(item){ return String(item.id) === String(current_group_id); });
    render_group_steps(existingGroup || {destinations: []});
    return;
  }
  if (!current_group_id) return;
  var groupItem = groups_cache.find(function(item){ return String(item.id) === String(current_group_id); });
  if (!groupItem) return;
  var ids = (groupItem.destinations || []).map(function(item){ return item.id; });
  var index = ids.indexOf(Number(destinationId));
  var nextIndex = index + direction;
  if (index < 0 || nextIndex < 0 || nextIndex >= ids.length) return;
  var temp = ids[index];
  ids[index] = ids[nextIndex];
  ids[nextIndex] = temp;
  globalSendCommandPage('dispatch_reorder', JSON.stringify({
    group_id: current_group_id,
    ids: ids
  }), null, null, function(ret){
    if (ret.ret === 'success') {
      var orderedSteps = ids.map(function(id){
        return groupItem.destinations.find(function(item){ return Number(item.id) === id; });
      }).filter(Boolean);
      groupItem.destinations = orderedSteps;
      render_group_steps(groupItem);
      render_destination_table();
      load_destinations();
    }
  });
}

$('body').on('click', '.step-up-btn', function(){ reorder_group_steps($(this).data('id'), -1); });
$('body').on('click', '.step-down-btn', function(){ reorder_group_steps($(this).data('id'), 1); });

$('body').on('click', '.step-del-btn', function(){
  var destinationId = String($(this).data('id'));
  var draftIndex = draft_destinations.findIndex(function(item){ return item._draft_id === destinationId; });
  if (draftIndex >= 0) {
    draft_destinations.splice(draftIndex, 1);
    var groupItem = groups_cache.find(function(item){
      return String(item.id) === String(current_group_id);
    });
    render_group_steps(groupItem || {destinations: []});
    return;
  }
  var step = destinations_cache.find(function(item){ return String(item.id) === destinationId; });
  open_action_confirm(
    '단계 삭제 확인',
    '이 실행 단계를 그룹에서 삭제하시겠습니까?',
    step ? step.name : '배포 ID: ' + destinationId,
    '삭제한 단계 설정은 복구할 수 없습니다.',
    function(){
      globalSendCommandPage('dispatch_delete', destinationId, null, null, function(ret){
        if (ret.ret === 'success') reopen_current_group();
      });
    }
  );
});

$('#close_destination_editor_btn').on('click', function(){
  $('#destinationEditor').hide();
});
