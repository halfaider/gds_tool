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
  select.val(selected);
}

function apply_profile_preset(serverType) {
  var preset = presets_cache[serverType] || {};
  $('#destination_method').val(preset.method || 'POST');
  $('#destination_url_template').val(preset.url_template || '');
  $('#destination_headers_template').val(preset.headers_template || '');
  $('#destination_params_template').val(preset.params_template || '');
  $('#destination_body_type').val(preset.body_type || 'none');
  $('#destination_body_template').val(preset.body_template || '');
  $('#destination_verify_ssl').bootstrapToggle(
    preset.verify_ssl !== false ? 'on' : 'off'
  );
  $('#profile_path_rules').val((preset.path_rules || []).map(
    format_profile_path_rule,
  ).join('\n'));

  var implementation = DispatchDestinations.resolve(serverType);
  implementation.applyPreset(preset);
  implementation.updateFields();
}

function open_profile_modal(profile) {
  profile = profile || {};
  var serverType = profile.server_type || 'webhook';
  var preset = presets_cache[serverType] || {};
  $('#profile_id').val(profile.id || '');
  $('#profile_name').val(profile.name || '');
  $('#profile_description').val(profile.description || '');
  render_server_type_options(serverType);

  $('#destination_method').val(profile.method || preset.method || 'POST');
  $('#destination_url_template').val(
    profile.url_template || preset.url_template || ''
  );
  $('#destination_headers_template').val(
    profile.headers_template || preset.headers_template || ''
  );
  $('#destination_params_template').val(
    profile.params_template || preset.params_template || ''
  );
  $('#destination_body_type').val(profile.body_type || preset.body_type || 'none');
  $('#destination_body_template').val(
    profile.body_template || preset.body_template || ''
  );
  $('#destination_verify_ssl').bootstrapToggle(
    profile.verify_ssl !== false ? 'on' : 'off'
  );
  $('#profile_path_rules').val((
    profile.path_rules || preset.path_rules || []
  ).map(format_profile_path_rule).join('\n'));

  var serverConfig = profile.server_config || {};
  var requestSettings = serverConfig.request_settings || {};
  if (Object.keys(requestSettings).length) {
    $('#destination_headers_template').val(
      requestSettings.headers_template || profile.headers_template || ''
    );
    $('#destination_params_template').val(
      requestSettings.params_template || profile.params_template || ''
    );
    $('#destination_body_template').val(
      requestSettings.body_template || profile.body_template || ''
    );
  }
  var connection = serverConfig.connection || {};
  $('#destination_url_template').val(
    connection.url || profile.url_template || preset.url_template || ''
  );

  var implementation = DispatchDestinations.resolve(serverType);
  implementation.load(profile, preset);
  if (!profile.id) {
    apply_profile_preset(serverType);
  } else {
    implementation.updateFields();
  }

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

$('#destination_server_type').on('change', function() {
  apply_profile_preset($(this).val());
});

$('#save_profile_btn').on('click', function() {
  var serverType = $('#destination_server_type').val();
  var implementation = DispatchDestinations.resolve(serverType);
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
    server_type: serverType,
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

  globalSendCommandPage('profile_save', JSON.stringify(payload), null, null, function(ret) {
    if (ret.ret === 'success') {
      $('#profileModal').modal('hide');
      load_destinations();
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
