(() => {
    const workspace = document.querySelector('[data-branding-workspace]');
    if (!workspace) return;

    const form = workspace.querySelector('form');
    const nameInput = workspace.querySelector('#id_name');
    const subtitleInput = workspace.querySelector('#id_subtitle');
    const browserTitleInput = workspace.querySelector('#id_browser_title');
    const logoSelect = workspace.querySelector('#id_logo_asset');
    const namePreview = workspace.querySelector('[data-branding-name]');
    const subtitlePreview = workspace.querySelector('[data-branding-subtitle]');
    const browserPreview = workspace.querySelector('[data-branding-browser-title]');
    const logoPreview = workspace.querySelector('[data-branding-logo]');
    const status = workspace.querySelector('[data-branding-status]');

    const valueOr = (input, fallback) => (input?.value || '').trim() || fallback;
    const update = () => {
        namePreview.textContent = valueOr(nameInput, workspace.dataset.defaultName);
        subtitlePreview.textContent = valueOr(subtitleInput, '获客与销售运营');
        browserPreview.textContent = `系统品牌 - ${valueOr(browserTitleInput, workspace.dataset.defaultTitle)}`;
        const selected = logoSelect?.selectedOptions?.[0];
        logoPreview.src = selected?.dataset.logoUrl || workspace.dataset.defaultLogoUrl;
    };
    const markDirty = () => {
        update();
        status.textContent = '尚未保存';
        status.classList.add('is-dirty');
    };

    [nameInput, subtitleInput, browserTitleInput, logoSelect].forEach((control) => {
        control?.addEventListener('input', markDirty);
        control?.addEventListener('change', markDirty);
    });
    form?.addEventListener('submit', () => {
        status.textContent = '正在保存';
        status.classList.remove('is-dirty');
    });
    update();
})();
