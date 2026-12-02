/* Progressive enhancement: replies and internal notes remain separate POSTs. */
(() => {
  'use strict';
  const provider = document.querySelector('[data-channel-account] select[name="provider"]');
  if (provider) {
    const updateProvider = () => {
      const form = provider.form;
      for (const [name, channel] of Object.entries({api_version:'meta',token:'meta',app_secret:'meta',verify_token:'meta',api_key:'ycloud',webhook_secret:'ycloud'})) {
        const field = form.elements[name];
        if (field) { field.closest('label').hidden = channel !== provider.value; field.disabled = channel !== provider.value; }
      }
    };
    provider.addEventListener('change', updateProvider);
    updateProvider();
  }
  const timeline = document.querySelector('.cv-timeline');
  const historyQuery = new URLSearchParams(window.location.search);
  const historyPage = historyQuery.get('messages_page');
  if (timeline && !historyQuery.has('messages_cursor') && (!historyPage || historyPage === '1')) timeline.scrollTop = timeline.scrollHeight;
  const forms = Array.from(document.querySelectorAll('[data-cv-compose], [data-cv-note], [data-draft-form]'));
  if (!forms.length) return;
  const composer = document.querySelector('[data-cv-composer]');
  if (composer) {
    const picker = composer.querySelector('[data-cv-mode-picker]');
    const buttons = Array.from(composer.querySelectorAll('[data-cv-mode]'));
    const select = mode => {
      buttons.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.cvMode === mode)));
      forms.forEach(form => { if (form.dataset.cvCompose) form.hidden = form.dataset.cvCompose !== mode; });
    };
    if (picker && buttons.length) {
      picker.hidden = false;
      const initial = buttons.some(b => b.dataset.cvMode === composer.dataset.cvInitial)
        ? composer.dataset.cvInitial : buttons[0].dataset.cvMode;
      select(initial);
      buttons.forEach(button => button.addEventListener('click', () => {
        select(button.dataset.cvMode);
        document.getElementById(button.getAttribute('aria-controls')).querySelector('textarea').focus();
      }));
    }
  }
  let pendingForm = null;
  let waitTimers = [];
  const clearWaitTimers = () => { waitTimers.forEach(clearTimeout); waitTimers = []; };
  const unconfirmed = '结果尚未确认。请先核对消息记录；重试时保留当前内容和原操作标识，勿重新创建同一操作。';
  let leaving = false;
  const dirtyForms = except => forms.filter(form => form !== except && form !== pendingForm
    && (form.querySelector('textarea[name="body"]')?.value.trim()
        || (form.hasAttribute('data-draft-form') && Array.from(form.querySelectorAll('input:not([type=hidden])')).some(field => field.value.trim()))));
  const guard = document.createElement('dialog');
  guard.className = 'cv-draft-dialog';
  guard.setAttribute('aria-labelledby', 'cv-draft-title');
  guard.innerHTML = '<h2 id="cv-draft-title">还有内容尚未提交</h2><p>继续操作会放弃未提交的回复或内部备注。切换撰写方式不会清空草稿。</p><div><button type="button" class="button neutral" data-cv-keep>继续编辑</button><button type="button" class="button primary" data-cv-leave>放弃草稿并继续</button></div>';
  document.body.appendChild(guard);
  let nextAction = null;
  const protect = action => { nextAction = action; if (!guard.open) guard.showModal(); };
  guard.querySelector('[data-cv-keep]').addEventListener('click', () => guard.close());
  guard.querySelector('[data-cv-leave]').addEventListener('click', () => {
    leaving = true;
    const action = nextAction;
    nextAction = null;
    guard.close();
    if (action) action();
  });
  guard.addEventListener('close', () => { if (!leaving) nextAction = null; });
  document.addEventListener('click', event => {
    const link = event.target.closest('a[href]');
    if (link && link.target !== '_blank' && !event.ctrlKey && !event.metaKey && !event.shiftKey && dirtyForms().length && !leaving) {
      event.preventDefault();
      protect(() => { window.location.href = link.href; });
    }
  });
  document.addEventListener('submit', event => {
    if (dirtyForms(event.target).length && !leaving) {
      event.preventDefault();
      const target = event.target;
      const submitter = event.submitter;
      protect(() => { target.requestSubmit(submitter); });
    }
  }, true);
  window.addEventListener('beforeunload', event => {
    if (dirtyForms().length && !leaving) { event.preventDefault(); event.returnValue = ''; }
  });
  const submitControls = forms.map(form => {
    const status = form.querySelector('[data-cv-submit-status]');
    const originalStatus = status?.textContent || '';
    const button = form.querySelector('button[type="submit"]');
    const businessDisabled = Boolean(button?.disabled);
    form.addEventListener('submit', event => {
      if (event.defaultPrevented) return;
      if (businessDisabled || pendingForm) { event.preventDefault(); return; }
      pendingForm = form;
      clearWaitTimers();
      if (status) {
        status.textContent = form.dataset.cvCompose === 'reply' ? '正在提交回复，尚未确认入队…' : '正在保存，尚未确认结果…';
        waitTimers = [
          setTimeout(() => {
            if (pendingForm === form) status.textContent = '仍在等待服务器确认，请勿重复提交。当前输入仍在页面中，可以复制留存。';
          }, 8000),
          setTimeout(() => {
            if (pendingForm === form) status.textContent = '等待时间较长，' + unconfirmed;
          }, 30000),
        ];
      }
      if (button) button.disabled = true;
    });
    return {form, button, businessDisabled, status, originalStatus};
  });
  window.addEventListener('pagehide', clearWaitTimers);
  window.addEventListener('pageshow', event => {
    // A normal show cannot cancel a request already being submitted. Restoring
    // a cached document ends that page's pending state, never its business gate.
    if (pendingForm && !event.persisted) return;
    const previousPending = pendingForm;
    clearWaitTimers();
    pendingForm = null;
    leaving = false;
    submitControls.forEach(({form, button, businessDisabled, status, originalStatus}) => {
      if (button) button.disabled = businessDisabled;
      if (status) status.textContent = event.persisted && previousPending === form ? unconfirmed : originalStatus;
    });
  });
})();
