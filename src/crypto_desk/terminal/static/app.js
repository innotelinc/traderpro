/* TraderPro Terminal entry point. All modules attach to window.TP. */
(() => {
  'use strict';
  if (window.TP && typeof window.TP.init === 'function') window.TP.init();
})();
