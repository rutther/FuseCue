(() => {
    'use strict';

    const triggers = new WeakMap();
    const openModals = new Set();
    const selector = [
        'a[href]',
        'area[href]',
        'button:not([disabled])',
        'input:not([disabled]):not([type="hidden"])',
        'select:not([disabled])',
        'textarea:not([disabled])',
        '[contenteditable="true"]',
        '[tabindex]:not([tabindex="-1"])',
    ].join(',');

    const isAvailable = (element) => {
        if (!(element instanceof HTMLElement)) return false;
        if (element.closest('[hidden], [aria-hidden="true"]')) return false;
        const style = window.getComputedStyle(element);
        return style.display !== 'none' && style.visibility !== 'hidden';
    };
    const focusable = (modal) => Array.from(modal.querySelectorAll(selector)).filter(isAvailable);

    const install = () => {
        document.addEventListener('show.bs.modal', (event) => {
            const modal = event.target.closest?.('.modal');
            if (!modal) return;
            const trigger = event.relatedTarget instanceof HTMLElement ? event.relatedTarget : document.activeElement;
            if (trigger instanceof HTMLElement && !modal.contains(trigger)) triggers.set(modal, trigger);
        });
        document.addEventListener('shown.bs.modal', (event) => {
            const modal = event.target.closest?.('.modal');
            if (modal) openModals.add(modal);
        });
        document.addEventListener('hidden.bs.modal', (event) => {
            const modal = event.target.closest?.('.modal');
            if (!modal) return;
            openModals.delete(modal);
            const trigger = triggers.get(modal);
            triggers.delete(modal);
            if (!(trigger instanceof HTMLElement) || !trigger.isConnected || trigger.disabled) return;
            window.requestAnimationFrame(() => {
                if (trigger.isConnected && !trigger.disabled) trigger.focus({preventScroll: true});
            });
        });
        document.addEventListener('keydown', (event) => {
            if (event.key !== 'Tab') return;
            const modal = event.target.closest?.('.modal');
            if (!modal || !openModals.has(modal)) return;
            const controls = focusable(modal);
            if (!controls.length) {
                event.preventDefault();
                modal.focus();
                return;
            }
            const first = controls[0];
            const last = controls[controls.length - 1];
            if (event.shiftKey && document.activeElement === first) {
                event.preventDefault();
                last.focus();
            } else if (!event.shiftKey && document.activeElement === last) {
                event.preventDefault();
                first.focus();
            }
        });
    };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', install, {once: true});
    } else {
        install();
    }
})();
