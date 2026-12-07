DispatchDestinations.register('bookoasis', {
  load: function(destination) {
    var serverConfig = (destination && destination.server_config) || {};
    var options = serverConfig.options || {};
    $('#destination_service_bookoasis_library_mappings').val(
      JSON.stringify(options.library_mappings || [], null, 2)
    );
  },
  applyPreset: function(preset) {
    var options = preset.options || {};
    $('#destination_service_bookoasis_library_mappings').val(
      JSON.stringify(options.library_mappings || [], null, 2)
    );
  },
  updateFields: function() {
    $('.destination-type-settings').removeClass('is-visible');
    $('#destination_service_bookoasis_fields').addClass('is-visible');
  },
  collect: function() {
    return {
      options: {
        library_mappings: JSON.parse(
          $('#destination_service_bookoasis_library_mappings').val() || '[]'
        )
      }
    };
  },
  validate: function() {
    try {
      JSON.parse($('#destination_service_bookoasis_library_mappings').val() || '[]');
      return true;
    } catch (error) {
      notify('BookOasis 라이브러리 매핑 JSON 형식이 올바르지 않습니다.', 'warning');
      return false;
    }
  }
});
