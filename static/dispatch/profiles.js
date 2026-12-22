// -----------------------------------------------------------------------------
// 서버 프로필 목록 및 편집
// -----------------------------------------------------------------------------
function format_profile_path_rule(rule) {
  if (!rule || typeof rule !== 'object' || Array.isArray(rule)) return '';
  return (rule.from || '') + '|' + (rule.to || '');
}

function collect_profile_path_rules() {
  var invalidLine = false;
  var rules = $('#profile_path_rules').val().split('\n').reduce(function(result, line) {
    line = line.trim();
    if (!line) return result;
    if (line.indexOf('|') === -1) {
      invalidLine = true;
      return result;
    }
    var parts = line.split('|');
    result.push({
      from: parts[0].trim(),
      to: parts.slice(1).join('|').trim()
    });
    return result;
  }, []);
  return invalidLine ? null : rules;
}

function render_preset_options(selectedPresetKey) {
  var select = $('#destination_preset_key');
  var selected = selectedPresetKey || select.val() || 'webhook';

  select.empty();
  preset_options_cache.forEach(function(option) {
    $('<option>')
      .val(option.preset_key)
      .text(option.label || option.preset_key)
      .appendTo(select);
  });
  select.val(selected);
}

function fill_profile_request_fields(settings, preset) {
  settings = settings || {};
  preset = preset || {};
  $('#destination_method').val(settings.method || preset.method || 'POST');
  $('#destination_url_template').val(
    settings.url_template || preset.url_template || ''
  );
  $('#destination_headers_template').val(
    settings.headers_template || preset.headers_template || ''
  );
  $('#destination_params_template').val(
    settings.params_template || preset.params_template || ''
  );
  $('#destination_body_type').val(
    settings.body_type || preset.body_type || 'none'
  );
  $('#destination_body_template').val(
    settings.body_template || preset.body_template || ''
  );
  $('#destination_verify_ssl').bootstrapToggle(
    settings.verify_ssl !== undefined
      ? (settings.verify_ssl !== false ? 'on' : 'off')
      : (preset.verify_ssl !== false ? 'on' : 'off')
  );
  $('#profile_path_rules').val((
    settings.path_rules || preset.path_rules || []
  ).map(format_profile_path_rule).join('\n'));
}

function update_profile_body_template_fields(presetKey) {
  var option = preset_options_cache.find(function(item) {
    return item.preset_key === presetKey;
  });
  var supported = !option || option.supports_body_template !== false;
  $('#destination_body_type_group, #destination_body_template_group').toggle(supported);
  if (!supported) {
    $('#destination_body_type').val('none');
    $('#destination_body_template').val('');
  }
}

function apply_profile_preset(presetKey) {
  var preset = presets_cache[presetKey] || {};
  fill_profile_request_fields(preset, preset);
  var implementation = DispatchDestinations.resolve(presetKey);
  implementation.applyPreset(preset);
  update_profile_body_template_fields(presetKey);
  implementation.updateFields();
}

function open_profile_modal(profile) {
  profile = profile || {};
  var presetKey = profile.preset_key || 'webhook';
  var preset = presets_cache[presetKey] || {};
  $('#profile_id').val(profile.id || '');
  $('#profile_name').val(profile.name || '');
  $('#profile_description').val(profile.description || '');
  render_preset_options(presetKey);

  var serverConfig = profile.server_config || {};
  var requestSettings = serverConfig.request_settings || {};
  var connection = serverConfig.connection || {};
  var formSettings = Object.assign({}, preset, profile);
  ['headers_template', 'params_template', 'body_template'].forEach(function(field) {
    if (Object.prototype.hasOwnProperty.call(requestSettings, field)) {
      formSettings[field] = requestSettings[field];
    }
  });
  if (connection.url) formSettings.url_template = connection.url;

  var implementation = DispatchDestinations.resolve(presetKey);
  implementation.load(profile, preset);
  if (!profile.id) {
    implementation.applyPreset(preset);
  }
  fill_profile_request_fields(formSettings, preset);
  update_profile_body_template_fields(presetKey);
  implementation.updateFields();

  $('#profileEditorTitle').text(profile.id ? '서버 프로필 수정' : '서버 프로필 추가');
  $('#profileModal').modal('show');
}

function collect_profile_server_config(typeSettings) {
  return {
    connection: {
      url: $('#destination_url_template').val()
    },
    options: (typeSettings || {}).options || {}
  };
}

$('#add_profile_btn').on('click', function() {
  open_profile_modal(null);
});

$('#destination_preset_key').on('change', function() {
  apply_profile_preset($(this).val());
});

$('#save_profile_btn').on('click', function() {
  var button = $(this);
  if (button.data('dispatchSubmitPending')) return;
  var presetKey = $('#destination_preset_key').val();
  var implementation = DispatchDestinations.resolve(presetKey);
  if (!implementation.validate()) return;

  var pathRules = collect_profile_path_rules();
  if (pathRules === null) {
    notify('경로 치환 규칙은 원본|대상 형식으로 입력하세요.', 'warning');
    return;
  }

  var payload = {
    id: $('#profile_id').val() || null,
    name: $('#profile_name').val(),
    description: $('#profile_description').val(),
    preset_key: presetKey,
    method: $('#destination_method').val(),
    url_template: $('#destination_url_template').val(),
    headers_template: $('#destination_headers_template').val(),
    params_template: $('#destination_params_template').val(),
    body_type: $('#destination_body_type').val(),
    body_template: $('#destination_body_template').val(),
    verify_ssl: $('#destination_verify_ssl').is(':checked'),
    path_rules: pathRules,
    request_settings: collect_request_settings(),
    server_config: collect_profile_server_config(implementation.collect())
  };

  if (!dispatch_begin_submit(button)) return;
  window.DispatchHistory.request('profile_save', [JSON.stringify(payload)], {
    success: function(ret) {
      if (ret.ret === 'success') {
        $('#profileModal').modal('hide');
        load_destinations();
      }
    },
    error: function() {
      dispatch_notify_request_error('서버 프로필 저장 요청에 실패했습니다.');
    },
    complete: function() {
      dispatch_end_submit(button);
    }
  });
});

$('body').on('click', '.profile-edit-btn', function() {
  var profileId = Number($(this).data('id'));
  var profile = profiles_cache.find(function(item) {
    return Number(item.id) === profileId;
  });
  if (profile) open_profile_modal(profile);
});

$('body').on('click', '.profile-del-btn', function() {
  var profileId = Number($(this).data('id'));
  var profile = profiles_cache.find(function(item) {
    return Number(item.id) === profileId;
  });
  if (!profile) return;

  open_action_confirm(
    '서버 프로필 삭제 확인',
    '이 서버 프로필을 삭제하시겠습니까?',
    profile.name,
    '사용 중인 실행 동작이 있으면 삭제할 수 없습니다.',
    function() {
      globalSendCommandPage('profile_delete', profileId, null, null, function(ret) {
        if (ret.ret === 'success') {
          load_destinations();
        }
      });
    }
  );
});
