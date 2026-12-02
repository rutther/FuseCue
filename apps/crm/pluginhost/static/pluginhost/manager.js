(() => {
  'use strict';
  const panel = document.querySelector('[data-status-url]');
  if (!panel) return;
  const active = new Set(['queued', 'running']);
  let status = panel.dataset.operationStatus;
  let stopped = false;
  let timer;
  const controller = new AbortController();
  async function refresh() {
    if (stopped || !active.has(status)) return;
    try {
      const response = await fetch(panel.dataset.statusUrl, {credentials: 'same-origin', cache: 'no-store', signal: controller.signal});
      if (!response.ok) throw new Error('status unavailable');
      const record = await response.json();
      status = record.status;
      panel.querySelector('[data-operation-label]').textContent = record.status_label;
      panel.querySelector('[data-operation-phase]').textContent = record.phase_label;
      const error = panel.querySelector('[data-operation-error]');
      error.textContent = record.error_message;
      error.hidden = !record.error_message;
      panel.querySelector('[data-operation-connection]').textContent = active.has(status) ? '' : '状态已更新，可刷新完整记录查看最新步骤。';
    } catch (error) {
      if (!stopped) panel.querySelector('[data-operation-connection]').textContent = '暂时无法更新状态，可手动刷新核对。';
    }
    if (!stopped && active.has(status)) timer = setTimeout(refresh, 5000);
  }
  window.addEventListener('pagehide', () => {stopped = true;clearTimeout(timer);controller.abort();}, {once: true});
  if (active.has(status)) timer = setTimeout(refresh, 3000);
})();
