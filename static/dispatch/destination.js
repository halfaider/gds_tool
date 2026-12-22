// -----------------------------------------------------------------------------
// 실행 동작의 프로필 선택 및 실행 정책 편집
// -----------------------------------------------------------------------------
var destination_editor_is_new = false;

function render_destination_profile_options(selectedProfileId) {
  var select = $('#destination_profile_id');
  select.empty();
  select.append($('<option>').val('').text('서버 프로필 선택'));
  profiles_cache.forEach(function(profile) {
    $('<option>')
      .val(profile.id)
      .text(profile.name + ' (' + get_preset_label(profile.preset_key) + ')')
      .appendTo(select);
  });
  select.val(selectedProfileId == null ? '' : String(selectedProfileId));
}

function render_destination_operation_options(profileId, selectedOperation) {
  var profile = profiles_cache.find(function(item) {
    return Number(item.id) === Number(profileId);
  });
  var options = profile
    ? DispatchDestinations.getOptions(profile.preset_key)
    : {operations: [], default_operation: ''};
  var operations = options.operations || [];
  var select = $('#destination_operation');
  select.empty();
  if (!operations.length) {
    select.append(
      $('<option>').val('').text('서버 프로필을 먼저 선택하세요.'),
    );
  }
  operations.forEach(function(operation) {
    $('<option>')
      .val(operation.value)
      .text(operation.label)
      .appendTo(select);
  });

  var operation = selectedOperation || options.default_operation;
  if (!operations.some(function(item) { return item.value === operation; })) {
    operation = options.default_operation || (operations[0] && operations[0].value) || '';
  }
  select.val(operation);
  select.prop('disabled', operations.length === 0);
}

function get_profile_destination_defaults(profileId) {
  var profile = profiles_cache.find(function(item) {
    return Number(item.id) === Number(profileId);
  });
  var presetKey = profile ? profile.preset_key : 'webhook';
  var preset = presets_cache[presetKey] || {};
  var options = DispatchDestinations.getOptions(presetKey);
  var buffer = preset.buffer || {};
  return {
    timeout: preset.timeout == null ? options.default_timeout : preset.timeout,
    rate_limit_count: preset.rate_limit_count == null ? 2 : preset.rate_limit_count,
    rate_limit_period: preset.rate_limit_period || 1,
    buffer_strategy: buffer.strategy || options.default_buffer_strategy,
    buffer_interval: buffer.interval == null
      ? (preset.buffer_interval == null
        ? options.default_buffer_interval
        : preset.buffer_interval)
      : buffer.interval
  };
}

function apply_profile_destination_defaults(profileId) {
  var defaults = get_profile_destination_defaults(profileId);
  $('#destination_timeout').val(defaults.timeout == null ? 60 : defaults.timeout);
  $('#destination_rate_limit_count').val(defaults.rate_limit_count);
  $('#destination_rate_limit_period').val(defaults.rate_limit_period);
  $('#destination_buffer_strategy').val(defaults.buffer_strategy || 'batch');
  $('#destination_buffer_interval').val(defaults.buffer_interval || 0);
}

function open_destination_modal(destination, groupId) {
  destination = destination || {};
  var selectedGroupId = groupId || destination.group_id || current_group_id;
  destination_editor_is_new = !destination.id && !destination._draft_id;
  current_draft_destination_id = destination._draft_id || null;

  $('#destination_id').val(current_draft_destination_id ? '' : (destination.id || ''));
  $('#destination_group_id').val(selectedGroupId || '');
  render_destination_profile_options(destination.profile_id);
  render_destination_operation_options(
    destination.profile_id, destination.operation,
  );

  $('#destination_name').val(destination.name || '');
  $('#destination_enabled').bootstrapToggle(destination.enabled !== false ? 'on' : 'off');
  if (destination.buffer) {
    $('#destination_buffer_strategy').val(destination.buffer.strategy || 'batch');
    $('#destination_buffer_interval').val(destination.buffer.interval == null ? 0 : destination.buffer.interval);
  }

  if (destination.profile_id) {
    var profileDefaults = get_profile_destination_defaults(destination.profile_id);
    $('#destination_timeout').val(
      destination.timeout == null ? profileDefaults.timeout : destination.timeout
    );
    $('#destination_rate_limit_count').val(
      destination.rate_limit_count == null
        ? profileDefaults.rate_limit_count
        : destination.rate_limit_count
    );
    $('#destination_rate_limit_period').val(
      destination.rate_limit_period == null
        ? profileDefaults.rate_limit_period
        : destination.rate_limit_period
    );
    if (!destination.buffer) {
      $('#destination_buffer_strategy').val(profileDefaults.buffer_strategy || 'batch');
      $('#destination_buffer_interval').val(profileDefaults.buffer_interval || 0);
    }
  } else if (profiles_cache.length) {
    $('#destination_profile_id').val(String(profiles_cache[0].id));
    apply_profile_destination_defaults(profiles_cache[0].id);
    render_destination_operation_options(profiles_cache[0].id, null);
  }

  $('#destinationEditorTitle').text(
    destination.id || current_draft_destination_id
      ? '실행 동작 수정'
      : '실행 동작 추가'
  );
  $('#destinationEditor').show();
  $('#destinationEditor')[0].scrollIntoView({
    behavior: 'smooth',
    block: 'nearest'
  });
}

function save_pending_draft_destinations(callback) {
  if (!current_group_id || !draft_destinations.length) {
    if (typeof callback === 'function') callback(true);
    return;
  }

  var destination = draft_destinations[0];
  var orderInput = $('#execution_plan_container .destination-order-input').filter(function() {
    return String($(this).data('id')) === String(destination._draft_id);
  }).first();
  var requestedOrder = Number(orderInput.val());
  var payload = $.extend({}, destination, {
    id: null,
    group_id: current_group_id,
    sort_order: orderInput.length && Number.isInteger(requestedOrder)
      ? requestedOrder
      : destination.sort_order
  });
  delete payload._draft_id;

  window.DispatchHistory.request('dispatch_save', [JSON.stringify(payload)], {
    success: function(ret) {
      if (ret.ret === 'success') {
        draft_destinations.shift();
        save_pending_draft_destinations(callback);
        return;
      }
      if (typeof callback === 'function') callback(false);
    },
    error: function() {
      dispatch_notify_request_error('실행 동작 저장 요청에 실패했습니다.');
      if (typeof callback === 'function') callback(false);
    }
  });
}

function get_next_group_destination_order() {
  var groupItem = groups_cache.find(function(item) {
    return String(item.id) === String(current_group_id);
  });
  var orders = (groupItem && groupItem.destinations || []).map(function(item) {
    return Number(item.sort_order || 0);
  });
  draft_destinations.forEach(function(item) {
    orders.push(Number(item.sort_order || 0));
  });
  return (orders.length ? Math.max.apply(null, orders) : -1) + 1;
}

function reopen_current_group() {
  if (!current_group_id) return;
  load_destinations(function() {
    var groupItem = groups_cache.find(function(item) {
      return String(item.id) === String(current_group_id);
    });
    if (groupItem) render_execution_plan(groupItem);
  });
}

$('#destination_profile_id').on('change', function() {
  render_destination_operation_options(
    $(this).val(), $('#destination_operation').val(),
  );
  if (destination_editor_is_new) {
    apply_profile_destination_defaults($(this).val());
  }
});

$('#save_destination_btn').on('click', function() {
  var button = $(this);
  if (button.data('dispatchSubmitPending')) return;
  var profileId = Number($('#destination_profile_id').val());
  var selectedProfile = profiles_cache.find(function(item) {
    return Number(item.id) === profileId;
  });
  if (!profileId || !selectedProfile) {
    notify('서버 프로필을 선택하세요. 먼저 서버 프로필을 등록해야 합니다.', 'warning');
    return;
  }

  var payload = {
    id: $('#destination_id').val() || null,
    group_id: $('#destination_group_id').val(),
    profile_id: profileId,
    preset_key: selectedProfile.preset_key,
    profile_name: selectedProfile.name,
    operation: $('#destination_operation').val() || '',
    enabled: $('#destination_enabled').is(':checked'),
    name: $('#destination_name').val(),
    timeout: parseInt($('#destination_timeout').val() || '0', 10),
    rate_limit_count: parseInt($('#destination_rate_limit_count').val() || '0', 10),
    rate_limit_period: parseInt($('#destination_rate_limit_period').val() || '1', 10),
    buffer: {
      strategy: $('#destination_buffer_strategy').val() || 'batch',
      interval: parseFloat($('#destination_buffer_interval').val() || '0')
    }
  };

  if (!dispatch_begin_submit(button)) return;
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
      draft.sort_order = get_next_group_destination_order();
      draft_destinations.push(draft);
    }
    current_draft_destination_id = null;
    $('#destinationEditor').hide();
    var groupItem = groups_cache.find(function(item) {
      return String(item.id) === String(current_group_id);
    });
    render_execution_plan(groupItem || {destinations: []});
    dispatch_end_submit(button);
    return;
  }

  window.DispatchHistory.request('dispatch_save', [JSON.stringify(payload)], {
    success: function(ret) {
      if (ret.ret === 'success') {
        $('#destinationEditor').hide();
        load_destinations(function() {
          var groupItem = groups_cache.find(function(item) {
            return String(item.id) === String(current_group_id);
          });
          if (groupItem) render_execution_plan(groupItem);
        });
      }
    },
    error: function() {
      dispatch_notify_request_error('실행 동작 저장 요청에 실패했습니다.');
    },
    complete: function() {
      dispatch_end_submit(button);
    }
  });
});

$('body').on('click', '.destination-edit-btn', function() {
  var destinationId = String($(this).data('id'));
  var destination = destinations_cache.find(function(item) {
    return String(item.id) === destinationId;
  });
  if (!destination) {
    destination = draft_destinations.find(function(item) {
      return item._draft_id === destinationId;
    });
  }
  open_destination_modal(destination, current_group_id);
});

$('body').on('click', '.destination-delete-btn', function() {
  var destinationId = String($(this).data('id'));
  var draftIndex = draft_destinations.findIndex(function(item) {
    return item._draft_id === destinationId;
  });
  if (draftIndex >= 0) {
    draft_destinations.splice(draftIndex, 1);
    var groupItem = groups_cache.find(function(item) {
      return String(item.id) === String(current_group_id);
    });
    render_execution_plan(groupItem || {destinations: []});
    return;
  }
  var destination = destinations_cache.find(function(item) {
    return String(item.id) === destinationId;
  });
  open_action_confirm(
    '실행 동작 삭제 확인',
    '이 실행 동작을 그룹에서 삭제하시겠습니까?',
    destination ? destination.name : '배포 ID: ' + destinationId,
    '삭제한 실행 동작 설정은 복구할 수 없습니다.',
    function() {
      globalSendCommandPage('dispatch_delete', destinationId, null, null, function(ret) {
        if (ret.ret === 'success') reopen_current_group();
      });
    }
  );
});

$('#close_destination_editor_btn').on('click', function() {
  $('#destinationEditor').hide();
});
