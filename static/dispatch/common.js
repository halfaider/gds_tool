// -----------------------------------------------------------------------------
// 상태 및 설정
// -----------------------------------------------------------------------------
var groups_cache = [];
var destinations_cache = [];
var profiles_cache = [];
var presets_cache = {};
var preset_options_cache = [];

var current_group_id = null;
var draft_destinations = [];
var draft_destination_seq = 0;
var current_draft_destination_id = null;

var current_log_page = 1;
var current_log_total_pages = 1;
var current_log_list = [];
var dispatch_log_overflow_item_ids = {};
var selected_dispatch_event_ids = {};
var dispatch_event_bulk_retry_in_progress = false;

var dispatch_log_socket = null;
var dispatch_log_list_request_id = 0;
var dispatch_log_refresh_timer = null;
var dispatch_log_refresh_pending = false;
var dispatch_log_refresh_in_progress = false;
var dispatch_log_live_refresh_enabled = true;
var dispatch_log_last_interaction = 0;
var pending_new_fp_item_ids = {};
var new_fp_item_notification_timer = null;
var dispatch_log_detail_refresh_timer = null;
var dispatch_log_detail_refresh_pending_ids = {};
var dispatch_log_detail_refresh_in_progress_ids = {};

function escapeHtml(str) {
  return String(str || '').replace(/[&<>"']/g, function(m) {
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m];
  });
}

function collect_request_settings() {
  return {
    headers_template: $('#destination_headers_template').val() || '',
    params_template: $('#destination_params_template').val() || '',
    body_template: $('#destination_body_template').val() || ''
  };
}

// -----------------------------------------------------------------------------
// 공통 확인 모달
// -----------------------------------------------------------------------------
function open_action_confirm(title, message, target, note, callback) {
  var body = '<p class="mb-2">' + escapeHtml(message) + '</p>';
  if (target) {
    body += '<div class="font-weight-bold text-break" style="white-space:pre-wrap;">' +
      escapeHtml(target) + '</div>';
  }
  if (note) {
    body += '<small class="text-muted d-block mt-2">' + escapeHtml(note) + '</small>';
  }

  var trigger = document.activeElement;
  var triggerInfo = null;
  var triggerButton = $(trigger);
  if (triggerButton.hasClass('event-action-retry-btn')) {
    triggerInfo = {
      type: 'action',
      eventId: triggerButton.data('event-id'),
      groupId: triggerButton.data('group-id'),
      destinationId: triggerButton.data('destination-id')
    };
  } else if (triggerButton.hasClass('event-retry-btn')) {
    triggerInfo = {
      type: 'event',
      eventId: triggerButton.data('id')
    };
  }

  var confirmModal = $('#confirm_modal');
  confirmModal.off('hidden.bs.modal.dispatchFocus').one(
    'hidden.bs.modal.dispatchFocus',
    function() {
      var focusTarget = trigger;
      if (
        !focusTarget ||
        !$.contains(document, focusTarget) ||
        $(focusTarget).is(':disabled')
      ) {
        focusTarget = null;
        if (triggerInfo) {
          var eventRow = $('#log_list_tbody .event-log-row').filter(function() {
            return String($(this).data('event-id')) === String(triggerInfo.eventId);
          }).first();

          if (eventRow.length && triggerInfo.type === 'action') {
            var actionButton = eventRow.next('.event-detail-row')
              .find('.event-action-retry-btn').filter(function() {
                var button = $(this);
                return String(button.data('group-id')) === String(triggerInfo.groupId) &&
                  String(button.data('destination-id')) === String(triggerInfo.destinationId);
              }).first();
            if (actionButton.length && !actionButton.is(':disabled')) {
              focusTarget = actionButton[0];
            }
          }

          if (!focusTarget && eventRow.length) {
            focusTarget = eventRow.find('.event-detail-btn')[0] ||
              eventRow.find('.event-retry-btn')[0];
          }
        }
      }

      if (
        focusTarget &&
        $.contains(document, focusTarget) &&
        !$(focusTarget).is(':disabled')
      ) {
        focusTarget.focus();
      } else {
        $('#log_search').trigger('focus');
      }
    }
  );

  var confirmButton = $('#confirm_button');
  var confirmed = false;

  // jQuery prop()에 함수 값을 전달하면 setter 콜백으로 즉시 실행되므로
  // DOM onclick 속성에 직접 할당해 실제 클릭 시점에만 확인 콜백을 실행한다.
  confirmButton.removeAttr('onclick');
  confirmButton[0].onclick = function() {
    if (confirmed) return;
    confirmed = true;
    if (typeof callback === 'function') callback();
  };

  confirmModal.off('hidden.bs.modal.dispatchConfirmCleanup').one(
    'hidden.bs.modal.dispatchConfirmCleanup',
    function() {
      confirmButton[0].onclick = null;
      confirmButton.removeAttr('onclick');
    }
  );

  $('#confirm_title').text(title);
  $('#confirm_body').html(body);
  confirmModal.modal('show');
}

// -----------------------------------------------------------------------------
// 페이지 초기화 및 배포 설정
// -----------------------------------------------------------------------------
$(document).ready(function(){
  // 페이지를 새로 열면 목록 자동 갱신을 기본 활성화한다.
  dispatch_log_live_refresh_enabled = true;
  var liveRefreshToggle = $('#dispatch_log_live_refresh');
  liveRefreshToggle
    .prop('checked', true)
    .bootstrapToggle({on: '갱신', off: '유지'});
  liveRefreshToggle
    .off('change.dispatchLogRefresh')
    .on('change.dispatchLogRefresh', function() {
      dispatch_log_live_refresh_enabled = $(this).is(':checked');
      if (dispatch_log_live_refresh_enabled) {
        // 비활성화 중 쌓인 신규 이벤트를 한 번에 반영한다.
        request_dispatch_log_refresh(null, true);
      } else {
        if (dispatch_log_refresh_timer) {
          clearTimeout(dispatch_log_refresh_timer);
          dispatch_log_refresh_timer = null;
        }
        if (new_fp_item_notification_timer) {
          clearTimeout(new_fp_item_notification_timer);
          new_fp_item_notification_timer = null;
        }
        pending_new_fp_item_ids = {};
        dispatch_log_refresh_pending = false;
        update_dispatch_log_live_status();
      }
    });

  // 프로필 설정과 실행 동작별 정책을 각각 실제 편집 모달로 이동한다.
  var profileFields = $('#profileModalSource').children().detach();
  $('#profileEditorFields').append(profileFields);
  $('#profileModalSource').remove();

  var destinationFields = $('#destinationEditorSource').children().detach();
  $('#destinationEditorFields').append(destinationFields);
  $('#destinationEditorSource').remove();


  load_destinations();
  load_log_state();
  connect_dispatch_socket();
});
