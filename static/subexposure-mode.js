window.includeSubexposures = () => document.getElementById('include-subexposures')?.value !== 'no';
document.addEventListener('DOMContentLoaded', () => {
    const toggle = document.getElementById('include-subexposures');
    if (!toggle) return;
    const updateLinks = () => {
        for (const anchor of document.querySelectorAll('a[href]')) {
            const url = new URL(anchor.getAttribute('href'), window.location.href);
            if (url.origin !== window.location.origin || url.pathname.startsWith('/static/')) continue;
            url.searchParams.set('include_subexposures', toggle.value);
            anchor.href = url.href;
        }
        for (const form of document.querySelectorAll('form[method="get"]')) {
            let input = form.querySelector('[name="include_subexposures"]');
            if (!input) { input = document.createElement('input'); input.type = 'hidden'; input.name = 'include_subexposures'; form.appendChild(input); }
            input.value = toggle.value;
        }
    };
    updateLinks();
    toggle.addEventListener('change', () => {
        document.cookie = 'metaGut_subexposures=' + toggle.value + '; path=/; max-age=31536000; SameSite=Lax';
        updateLinks();
        const url = new URL(window.location.href);
        url.searchParams.set('include_subexposures', toggle.value);
        const analyze = document.getElementById('analyze-btn');
        if (analyze) {
            window.history.replaceState({}, '', url);
            window.dispatchEvent(new Event('subexposuremodechange'));
        } else {
            window.location.assign(url.href);
        }
    });
});
