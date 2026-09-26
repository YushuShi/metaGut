(() => {
    'use strict';
    const header = document.querySelector('.site-header');
    if (!header) return;
    const thyroid = false;
    const current = () => new URL(location.href);
    const slug = value => String(value || '').toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_|_$/g, '');
    const control = (...ids) => ids.map(id => document.getElementById(id)).find(Boolean);
    const sizeHeader = () => document.documentElement.style.setProperty('--site-header-height', `${header.getBoundingClientRect().height}px`);
    sizeHeader();
    if (window.ResizeObserver) new ResizeObserver(sizeHeader).observe(header);
    else window.addEventListener('resize', sizeHeader);

    // Restore navigation choices before the analysis page initializes its catalog.
    if (location.pathname === '/') {
        const disease = control('disease');
        const wanted = current().searchParams.get('disease') || current().searchParams.get('scope');
        if (disease && wanted) {
            if (disease.options) {
                const option = Array.from(disease.options).find(item => item.value === wanted || item.dataset.scopeKey === wanted || slug(item.value) === slug(wanted));
                if (option) disease.value = option.value;
            } else disease.value = wanted;
        }
        const outcome = control('outcome', 'endpoint');
        const requestedOutcome = current().searchParams.get('outcome');
        if (outcome?.options && requestedOutcome) {
            const option = Array.from(outcome.options).find(item => item.value.toLowerCase() === requestedOutcome.toLowerCase());
            if (option) outcome.value = option.value;
        }
    }

    function syncLinks() {
        const source = current();
        const disease = control('disease', 'selection-disease', 'selection-scope', 'summary-disease', 'summary-scope');
        const option = disease?.selectedOptions?.[0];
        const diseaseValue = option?.dataset.disease || disease?.value || source.searchParams.get('disease') || source.searchParams.get('scope');
        const scopeKey = option?.dataset.scopeKey || slug(diseaseValue);
        const exposure = control('selection-exposure', 'exposure');
        const outcome = control('selection-outcome', 'outcome', 'endpoint');
        const fields = {
            smoking_status: ['filter-smoking-status', 'summary-smoking-status', 'selection-smoking-status'],
            ethnicity: ['filter-ethnicity', 'summary-ethnicity', 'selection-ethnicity'],
            gender: ['filter-gender', 'summary-gender', 'selection-gender'],
            include_subexposures: ['include-subexposures'],
        };
        const language = window.MetaGutI18n?.getLanguage() || document.documentElement.lang || 'en';
        const mode = control('include-subexposures')?.value || source.searchParams.get('include_subexposures') || 'yes';
        for (const form of document.querySelectorAll('form')) {
            if (form.method.toLowerCase() !== 'get') continue;
            for (const [name, value] of Object.entries({lang: language, include_subexposures: mode})) {
                let input = form.querySelector(`input[name="${name}"]`);
                if (!input) {
                    input = document.createElement('input');
                    input.type = 'hidden';
                    input.name = name;
                    form.appendChild(input);
                }
                input.value = value;
            }
        }
        for (const link of header.querySelectorAll('a[data-site-link]')) {
            const url = new URL(link.href, location.href);
            for (const key of ['exposure', 'outcome']) {
                if (source.searchParams.has(key)) url.searchParams.set(key, source.searchParams.get(key));
            }
            url.searchParams.set('lang', language);
            url.searchParams.delete('scope');
            url.searchParams.delete('disease');
            if (diseaseValue) {
                if (thyroid && url.pathname === '/summary') url.searchParams.set('scope', scopeKey);
                else if (thyroid && url.pathname === '/study-selection') url.searchParams.set('scope', diseaseValue);
                else url.searchParams.set('disease', diseaseValue);
            }
            for (const [key, ids] of Object.entries(fields)) {
                const field = control(...ids);
                if (field) url.searchParams.set(key, field.value);
                else if (source.searchParams.has(key)) url.searchParams.set(key, source.searchParams.get(key));
            }
            if (exposure?.value) url.searchParams.set('exposure', exposure.dataset?.canonicalExposure || exposure.value);
            if (outcome?.value) url.searchParams.set('outcome', outcome.value);
            link.href = url.pathname + url.search + url.hash;
        }
    }
    syncLinks();
    document.addEventListener('change', syncLinks);
    document.addEventListener('submit', syncLinks, true);
    window.addEventListener('metagut:languagechange', syncLinks);
    header.addEventListener('click', event => {
        if (event.target.closest('a[data-site-link]')) syncLinks();
    }, true);
})();
