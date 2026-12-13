/* Clipboard helpers and background job polling. */
(function ($) {
  'use strict';
  const messagesEl = document.getElementById('i18n-messages');
  const messages = messagesEl ? JSON.parse(messagesEl.textContent) : {};
  $(function () {
    $(document).on('click', '[data-copy]', function () {
      const button = $(this);
      const value = button.attr('data-copy');
      if (!value || !navigator.clipboard) return;
      navigator.clipboard.writeText(value).then(function () {
        const status = button.closest('[data-copy-scope]').find('[data-copy-status]');
        if (status.length) status.text(messages.copied || 'Copied');
      });
    });
    let timer, attempts = 0;
    function poll(repository, job) {
      $.getJSON('/repositories/' + repository + '/jobs/' + job).done(function (data) {
        const terminal = ['succeeded', 'failed', 'superseded', 'auth_failed'].includes(data.status);
        $('.job-status').text(data.status === 'succeeded' ? messages.job_succeeded : data.queue_pending ? messages.job_pending : terminal ? messages.job_finished : messages.job_running);
        if (data.status === 'succeeded') {const url = new URL(location.href); url.searchParams.delete('job_id'); location.replace(url);}
        else if (!terminal && ++attempts < 60) timer = setTimeout(function () {poll(repository, job);}, 3000);
      }).fail(function () {$('.job-status').text(messages.job_unavailable);});
    }
    const job = new URL(location.href).searchParams.get('job_id');
    if (job && /^\d+$/.test(job) && $('.job-status').length) poll($('.job-status').data('repository'), job);
    $(window).on('pagehide', function () {clearTimeout(timer);});
  });
})(jQuery);
