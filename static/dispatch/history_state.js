// -----------------------------------------------------------------------------
// Dispatch History 상태
// -----------------------------------------------------------------------------
(function(global) {
  'use strict';

  global.DispatchHistory = global.DispatchHistory || {};
  global.DispatchHistory.state = {
    page: 1,
    total: 0,
    totalPages: 1,
    items: [],
    selectedEventIds: {},
    bulkRetryInProgress: false,
    retryInProgress: {},
    retryRequestIds: {},
    liveRefreshEnabled: true,
    listRequestId: 0,
    listRequestInProgress: false,
    detailRequests: {},
    socket: null,
    refresh: {
      timer: null,
      updateInProgress: false,
      pendingEventIds: {},
      pendingDetailIds: {},
      inFlightDetailIds: {},
      pendingNewItemIds: {},
      lastInteractionAt: 0
    }
  };
})(window);
