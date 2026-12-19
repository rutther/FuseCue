(() => {
    'use strict';

    const safePart = (value) => String(value || 'field').replace(/[^a-zA-Z0-9_-]+/g, '-');
    const appendDescription = (control, id) => {
        if (!control || !id) return;
        const ids = new Set((control.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean));
        ids.add(id);
        control.setAttribute('aria-describedby', Array.from(ids).join(' '));
    };
    const controlFor = (form, name) => {
        if (!form || !name) return null;
        const controls = Array.from(form.querySelectorAll('input, select, textarea, button'));
        const declared = controls.find((control) => control.dataset.errorControlFor === name);
        if (declared) return declared;
        return controls.find((control) => control.name === name && control.type !== 'hidden') || null;
    };
    const prepare = (root = document) => {
        Array.from(root.querySelectorAll('form')).forEach((form, formIndex) => {
            Array.from(form.querySelectorAll('[data-error-for]')).forEach((feedback, feedbackIndex) => {
                const name = feedback.dataset.errorFor;
                if (!feedback.id) feedback.id = `nc-error-${formIndex}-${feedbackIndex}-${safePart(name)}`;
                feedback.setAttribute('role', 'alert');
                feedback.setAttribute('aria-live', 'polite');
                appendDescription(controlFor(form, name), feedback.id);
            });
        });
    };

    window.ncFormErrors = {prepare, controlFor};
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', () => prepare(), {once: true});
    } else {
        prepare();
    }
})();
