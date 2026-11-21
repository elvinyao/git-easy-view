(function ($) {
  'use strict';
  $(function () {
    function relativeTimes(root) {
      const formatter = new Intl.RelativeTimeFormat(document.documentElement.lang || 'en', {numeric: 'auto'});
      $(root).find('time[data-relative-time]').each(function () {
        let value = this.getAttribute('datetime');
        if (!value) return;
        if (!/(Z|[+-]\d\d:\d\d)$/.test(value)) value += 'Z';
        const seconds = (Date.parse(value) - Date.now()) / 1000;
        if (!Number.isFinite(seconds)) return;
        const unit = Math.abs(seconds) < 60 ? ['second', 1] : Math.abs(seconds) < 3600 ? ['minute', 60] : Math.abs(seconds) < 86400 ? ['hour', 3600] : ['day', 86400];
        this.textContent = formatter.format(Math.round(seconds / unit[1]), unit[0]);
      });
    }
    function revealTarget(hash) {
      if (!hash) return;
      const target = document.getElementById(hash.slice(1));
      if (!target) return;
      const repository = target.closest('[data-overview-repository]');
      const details = repository && repository.querySelector('.repository-branches');
      if (details) details.open = true;
    }
    $(window).on('hashchange', function () { revealTarget(location.hash); });
    revealTarget(location.hash);
    relativeTimes(document);
    $(document).on('gev:updated', function () { relativeTimes(document); });
  });
})(jQuery);
