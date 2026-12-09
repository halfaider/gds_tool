// -----------------------------------------------------------------------------
// 수동 데이터 주입 및 단건 배포 테스트
// -----------------------------------------------------------------------------
var dispatch_inject_state_loaded = false;
var dispatch_inject_state_loading = false;
var dispatch_inject_state_callbacks = [];

function load_dispatch_inject_state(callback) {
  if (dispatch_inject_state_loaded) {
    if (typeof callback === 'function') callback(true);
    return;
  }
  if (typeof callback === 'function') {
    dispatch_inject_state_callbacks.push(callback);
  }
  if (dispatch_inject_state_loading) return;

  dispatch_inject_state_loading = true;
  globalSendCommandPage('dispatch_inject_state', 'get', null, null, function(ret) {
    dispatch_inject_state_loading = false;
    if (ret.ret === 'success') {
      apply_inject_state(ret.state);
      dispatch_inject_state_loaded = true;
    }

    var callbacks = dispatch_inject_state_callbacks;
    dispatch_inject_state_callbacks = [];
    callbacks.forEach(function(complete) {
      complete(dispatch_inject_state_loaded);
    });
  });
}

function run_destination_test(destinationId) {
  var destination = destinations_cache.find(function(item) {
    return String(item.id) === String(destinationId);
  });
  var formState = get_inject_form_state();
  var saveItem = $('#inj_save_item').is(':checked');
  var payload = {
    destination_id: destinationId,
    sample: {
      mode: formState.mode,
      scan_mode: formState.scan_mode,
      gds_path: formState.gds_path,
      channel: formState.channel,
      user: formState.user,
      is_folder: formState.is_folder
    },
    state: {
      form: formState,
      raw_json: $('#inj_raw_json').val(),
      save_item: saveItem
    }
  };
  var profile = destination
    ? profiles_cache.find(function(item) {
      return Number(item.id) === Number(destination.profile_id);
    })
    : null;
  var testInfo = profile
    ? DispatchDestinations.resolve(profile.server_type).getTestInfo(profile)
    : {
      target: '',
      note: '선택한 서버 프로필의 연결 설정으로 테스트 요청을 전송합니다.'
    };
  var operationLabel = profile && destination
    ? get_destination_operation_label(profile.server_type, destination.operation)
    : '';
  var target = destination
    ? destination.name + ' (ID: ' + destinationId + ')' +
      (profile ? ' · ' + profile.name : '') +
      (operationLabel ? ' · ' + operationLabel : '') +
      (testInfo.target ? '\n' + testInfo.target : '')
    : '배포 ID: ' + destinationId;
  var sampleInfo = '테스트 데이터: ' + payload.sample.mode + ' / ' +
    payload.sample.scan_mode + '\n' + payload.sample.gds_path;

  open_action_confirm(
    '배포 테스트 확인',
    '샘플 데이터를 사용해 이 실행 동작을 테스트하시겠습니까?',
    target + '\n' + sampleInfo,
    testInfo.note,
    function() {
      globalSendCommandPage('dispatch_test_single', JSON.stringify(payload), null, null, function(ret) {
        showModal(ret.data || ret, '단건 배포 테스트 결과');
        window.DispatchHistory.loadLogs(1);
      });
    }
  );
}

$('body').on('click', '.destination-test-btn', function() {
  var destinationId = $(this).data('id');
  var button = $(this);
  button.prop('disabled', true);
  load_dispatch_inject_state(function(loaded) {
    button.prop('disabled', false);
    if (!loaded) {
      notify('기존 테스트 데이터를 불러오지 못했습니다. 다시 시도해 주세요.', 'warning');
      return;
    }
    run_destination_test(destinationId);
  });
});

// -----------------------------------------------------------------------------
// 수동 주입 데이터 처리
// -----------------------------------------------------------------------------
function get_inject_form_state() {
  var folderValue = $('#inj_is_folder').val();
  return {
    channel: $('#inj_channel').val(),
    mode: $('#inj_mode').val(),
    scan_mode: $('#inj_scan_mode').val(),
    gds_path: $('#inj_gds_path').val(),
    user: $('#inj_user').val(),
    is_folder: folderValue === '' ? null : folderValue === 'true'
  };
}

function apply_inject_state(state) {
  state = state || {};
  var form = state.form || {};
  if (form.channel != null) $('#inj_channel').val(form.channel);
  if (form.mode != null) $('#inj_mode').val(form.mode);
  if (form.scan_mode != null) $('#inj_scan_mode').val(form.scan_mode);
  if (form.gds_path != null) $('#inj_gds_path').val(form.gds_path);
  if (form.user != null) $('#inj_user').val(form.user);
  if (form.is_folder === true) $('#inj_is_folder').val('true');
  else if (form.is_folder === false) $('#inj_is_folder').val('false');
  else $('#inj_is_folder').val('');
  if (state.raw_json != null) $('#inj_raw_json').val(state.raw_json);
  if (state.save_item != null) $('#inj_save_item').prop('checked', !!state.save_item);
}

$('#open_inject_btn').on('click', function(){
  var button = $(this);
  $('#inject_result_box').hide().text('');
  button.prop('disabled', true);
  load_dispatch_inject_state(function(loaded) {
    button.prop('disabled', false);
    if (!loaded) {
      notify('기존 테스트 데이터를 불러오지 못했습니다. 다시 시도해 주세요.', 'warning');
      return;
    }
    $('#injectModal').modal('show');
  });
});

$(document).ready(function() {
  load_dispatch_inject_state();
});

function run_inject(dryRun) {
  var isRaw = $('#tab-raw-link').hasClass('active');
  var formState = get_inject_form_state();
  var saveItem = $('#inj_save_item').is(':checked');
  var payload = {
    dry_run: dryRun,
    save_item: saveItem,
    state: {
      form: formState,
      raw_json: $('#inj_raw_json').val(),
      save_item: saveItem
    }
  };
  if (isRaw) {
    payload.raw_json = $('#inj_raw_json').val();
  } else {
    payload.channel = formState.channel;
    payload.mode = formState.mode;
    payload.scan_mode = formState.scan_mode;
    payload.gds_path = formState.gds_path;
    payload.user = formState.user;
    payload.is_folder = formState.is_folder;
  }
  globalSendCommandPage('dispatch_inject', JSON.stringify(payload), null, null, function(ret) {
    $('#inject_result_box').show().text(JSON.stringify(ret, null, 2));
    if (!dryRun) setTimeout(function() { window.DispatchHistory.loadLogs(1); }, 800);
  });
}

$('#run_dry_inject_btn').on('click', function(){ run_inject(true); });
$('#run_live_inject_btn').on('click', function(){ run_inject(false); });
