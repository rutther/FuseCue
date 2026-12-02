'use strict';
const filter = document.querySelector('#record-kind');
filter.addEventListener('change', () => filter.form.requestSubmit());
const dialog = document.querySelector('#mail-dialog');
if (dialog) {
    dialog.showModal();
    dialog.addEventListener('cancel', event => {
        event.preventDefault();
        location.assign(dialog.querySelector('[aria-label="关闭"]').href);
    });
    const fields = dialog.querySelector('form').elements;
    const preview = dialog.querySelector('#preview');
    if (preview) {
        const sample = {姓名:'示例联系人', 公司:'示例公司', 表单:'官网咨询', 留言:'想了解服务详情。',
                        线索编号:'123', 详情链接:'〔打开线索详情〕'};
        let target = fields.body;
        const render = text => text.replace(/\{([^{}]+)\}/g, (token, name) => sample[name] || token);
        function update() {
            const selected = fields.form.selectedOptions[0];
            sample.表单 = selected.value ? selected.text : '官网咨询';
            dialog.querySelector('[data-preview-subject]').textContent = render(fields.subject.value);
            dialog.querySelector('[data-preview-body]').textContent = render(fields.body.value);
            dialog.querySelector('[data-field="delay_minutes"]').hidden = fields.kind.value !== 'overdue';
        }
        for (const field of [fields.subject, fields.body]) field.addEventListener('focus', () => { target = field; });
        dialog.addEventListener('input', update);
        dialog.querySelectorAll('[data-token]').forEach(button => button.addEventListener('click', () => {
            target.setRangeText('{' + button.dataset.token + '}', target.selectionStart, target.selectionEnd, 'end');
            target.focus();
            update();
        }));
        update();
        if (location.hash === '#preview') {
            preview.open = true;
            preview.scrollIntoView({block:'center'});
        }
    }
}
