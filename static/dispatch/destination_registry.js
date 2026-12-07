(function(global) {
  var destinationImplementations = {};

  var baseDestination = {
    load: function() {},
    applyPreset: function() {},
    updateFields: function() {
      $('.destination-type-settings').removeClass('is-visible');
    },
    collect: function() {
      return {options: {}};
    },
    validate: function() {
      return true;
    },
    getTestInfo: function(destination) {
      var serverConfig = destination.server_config || {};
      var connection = serverConfig.connection || {};
      return {
        target: connection.url || destination.url_template || '',
        note: '입력한 URL과 요청 설정을 사용해 실제 배포 요청을 전송합니다.'
      };
    }
  };

  function register(destinationUiType, implementation) {
    destinationImplementations[destinationUiType] = $.extend({}, baseDestination, implementation || {});
  }

  function getOptions(serverType) {
    return (global.preset_options_cache || []).find(function(item) {
      return item.server_type === serverType;
    }) || {
      server_type: serverType,
      destination_ui_type: 'default',
      operations: [],
      default_operation: '',
      default_timeout: 60,
      default_buffer_strategy: 'batch',
      default_buffer_interval: 0
    };
  }

  function resolve(serverType) {
    var option = getOptions(serverType);
    return destinationImplementations[option.destination_ui_type] || baseDestination;
  }

  global.DispatchDestinations = {
    getOptions: getOptions,
    register: register,
    resolve: resolve
  };
})(window);
