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

function escapeHtml(str) {
  return String(str == null ? '' : str).replace(/[&<>"']/g, function(m) {
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m];
  });
}

function dispatch_focus_without_scroll(element) {
  if (!element) return;
  try {
    element.focus({preventScroll: true});
  } catch (error) {
    element.focus();
  }
}

function collect_request_settings() {
  return {
    headers_template: $('#destination_headers_template').val() || '',
    params_template: $('#destination_params_template').val() || '',
    body_template: $('#destination_body_template').val() || ''
  };
}

function dispatch_begin_submit(button) {
  if (button.data('dispatchSubmitPending')) return false;
  button.data('dispatchSubmitPending', true);
  button.data('dispatchSubmitWasDisabled', button.prop('disabled'));
  button.prop('disabled', true);
  return true;
}

function dispatch_end_submit(button) {
  if (!button || !button.data('dispatchSubmitPending')) return;
  var wasDisabled = button.data('dispatchSubmitWasDisabled');
  button.removeData('dispatchSubmitPending');
  button.removeData('dispatchSubmitWasDisabled');
  button.prop('disabled', !!wasDisabled);
}

function dispatch_notify_request_error(message) {
  notify(message || '요청에 실패했습니다. 서버 연결 상태를 확인하세요.', 'danger');
}

function move_template_fields(sourceSelector, targetSelector) {
  var source = $(sourceSelector);
  $(targetSelector).append(source.children().detach());
  source.remove();
}

// -----------------------------------------------------------------------------
// 공통 확인 모달
// -----------------------------------------------------------------------------
function open_action_confirm(title, message, target, note, callback) {
  var body = '<p class="mb-2">' + escapeHtml(message) + '</p>';
  if (target) {
    body += '<div class="font-weight-bold text-break dispatch-confirm-target">' +
      escapeHtml(target) + '</div>';
  }
  if (note) {
    body += '<small class="text-muted d-block mt-2">' + escapeHtml(note) + '</small>';
  }

  var trigger = document.activeElement;
  var triggerScrollTop = $(window).scrollTop();
  var triggerButton = $(trigger);
  var preserveScroll = triggerButton.hasClass('dispatch-history-action');
  var triggerInfo = null;
  if (triggerButton.hasClass('event-action-retry-btn')) {
    triggerInfo = {
      type: 'action',
      eventId: triggerButton.data('event-id'),
      jobId: triggerButton.data('job-id'),
      groupId: triggerButton.data('group-id'),
      destinationId: triggerButton.data('destination-id')
    };
  } else if (triggerButton.hasClass('event-retry-btn')) {
    triggerInfo = {
      type: 'event',
      eventId: triggerButton.data('id')
    };
  } else if (triggerButton.is('#dispatch_log_bulk_retry_btn')) {
    triggerInfo = {
      type: 'bulk'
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
        if (triggerInfo && triggerInfo.type !== 'bulk') {
          var eventRow = $('#log_list_tbody .event-log-row').filter(function() {
            return String($(this).data('event-id')) === String(triggerInfo.eventId);
          }).first();

          if (eventRow.length && triggerInfo.type === 'action') {
            var actionButton = eventRow.next('.event-detail-row')
              .find('.event-action-retry-btn').filter(function() {
                var button = $(this);
                return String(button.data('job-id')) === String(triggerInfo.jobId) &&
                  String(button.data('group-id')) === String(triggerInfo.groupId) &&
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
        !focusTarget ||
        !$.contains(document, focusTarget) ||
        $(focusTarget).is(':disabled')
      ) {
        focusTarget = $('#log_search')[0];
      }

      if (focusTarget) {
        if (preserveScroll) {
          dispatch_focus_without_scroll(focusTarget);
          $(window).scrollTop(triggerScrollTop);
        } else {
          focusTarget.focus();
        }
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
  // 프로필 설정과 실행 동작별 정책을 각각 실제 편집 모달로 이동한다.
  move_template_fields('#profileModalSource', '#profileEditorFields');
  move_template_fields('#destinationEditorSource', '#destinationEditorFields');


  load_destinations();
});
