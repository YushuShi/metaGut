function numericInputValue(value) {
    if (value === null || value === undefined || String(value).trim() === '') return '';
    const number = Number(value);
    return Number.isFinite(number) ? number.toFixed(3) : '';
}

function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, character => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    })[character]);
}


let currentStudies = [];
let allStudies = []; // Store full dataset
let currentSort = { field: 'Quality Score', direction: 'asc' };
let useDownstream = false;
let lastHeadlineData = null; // Store original RR results for transformation
let lastHeadlineStudyCount = null;
let lastAnalysisContext = null;
let lastUpdatedValue = null;
let lastPlotLocale = 'en';
let pendingLocalePlotRefresh = false;

function uiText(source, variables = {}) {
    if (window.MetaGutI18n) return window.MetaGutI18n.t(source, variables);
    return String(source).replace(/\{([a-zA-Z0-9_]+)\}/g, (match, key) => (
        Object.prototype.hasOwnProperty.call(variables, key) ? String(variables[key]) : match
    ));
}

function uiLocale() {
    if (window.MetaGutI18n) return window.MetaGutI18n.getLanguage();
    return document.documentElement.lang || 'en';
}

function uiNumber(value) {
    return Number(value).toLocaleString(uiLocale());
}

function cacheBustedAssetUrl(value) {
    if (/^(data:|blob:)/.test(String(value || ''))) return value;
    const raw = String(value || '').replace(/^\/+/, '');
    const separator = raw.includes('?') ? '&' : '?';
    return `/${raw}${separator}ui_t=${Date.now()}`;
}

// Global Error Handler for Debugging
window.onerror = function (msg, url, line, col, error) {
    console.error("Global Error:", msg, "at", url, ":", line);
    const errorMsg = document.getElementById('error-message');
    if (errorMsg) {
        errorMsg.textContent = uiText('JavaScript Error: {message} (at line {line})', { message: msg, line });
        errorMsg.classList.remove('hidden');
    }
};

document.addEventListener('DOMContentLoaded', async () => {
    console.log("MetaGut JS Loaded - v1.6");

    // Elements
    const elements = {
        outcome: document.getElementById('outcome'),
        stageFilterContainer: document.getElementById('stage-filter-container'),
        exposure: document.getElementById('exposure'),
        exposureOptions: document.getElementById('exposure-options'),
        disease: document.getElementById('disease'),
        diseaseTree: document.getElementById('disease-tree'),
        diseaseTrigger: document.getElementById('disease-trigger'),
        diseaseTriggerLabel: document.getElementById('disease-trigger-label'),
        diseaseMenu: document.getElementById('disease-menu'),
        analyzeBtn: document.getElementById('analyze-btn'),
        updateBtn: document.getElementById('update-btn'),
        loading: document.getElementById('loading'),
        results: document.getElementById('results'),
        errorMsg: document.getElementById('error-message'),
        filterTiming: document.getElementById('filter-timing'),
        filterMinCases: document.getElementById('filter-min-cases'),
        filterStage: document.getElementById('filter-stage'),
        filterQuality: document.getElementById('filter-quality'),
        filterMeasure: document.getElementById('filter-measure'),
        filterExposureType: document.getElementById('filter-exposure-type'),
        selectAllCheckbox: document.getElementById('select-all-checkbox'),
        selectAllBtn: document.getElementById('select-all-btn'),
        exportStudiesBtn: document.getElementById('export-studies-btn'),
        deselectAllBtn: document.getElementById('deselect-all-btn'),
        studiesTbody: document.querySelector('#studies-table tbody'),
        forestPlot: document.getElementById('forest-plot'),
        funnelPlot: document.getElementById('funnel-plot'),
        headlineResult: document.getElementById('headline-result'),
        pooledEs: document.getElementById('pooled-es'),
        pooledCi: document.getElementById('pooled-ci'),
        interpretation: document.getElementById('interpretation'),
        lastUpdated: document.getElementById('last-updated'),
        heterogeneityStats: document.getElementById('heterogeneity-stats'),
        valI2: document.getElementById('val-i2'),
        valTau2: document.getElementById('val-tau2'),
        valEggers: document.getElementById('val-eggers'),
        funnelInterpretation: document.getElementById('funnel-interpretation'),
        resultsInterpretation: document.getElementById('results-interpretation'),
        influenceSection: document.getElementById('influence-section'),
        baujatPlot: document.getElementById('baujat-plot'),
        looTbody: document.getElementById('loo-tbody'),
        synonymsBox: document.getElementById('synonyms-box'),
        synonymsPills: document.getElementById('synonyms-pills'),
        displayMeasure: document.getElementById('display-measure'),
        pooledLabel: document.getElementById('pooled-label'),
        pooledPowerAnalysis: document.getElementById('pooled-power-analysis'),
        pooledIncidence: document.getElementById('pooled-incidence'),
        pooledPowerEsText: document.getElementById('pooled-power-es-text'),
        pooledPowerNTotal: document.getElementById('pooled-power-n-total'),
        pooledPowerCases: document.getElementById('pooled-power-cases'),
        powerAlpha: document.getElementById('power-alpha'),
        powerValue: document.getElementById('power-value'),
        powerSides: document.getElementById('power-sides'),
        powerEffect: document.getElementById('power-effect'),
        powerArms: document.getElementById('power-arms'),
        powerTextDisplay: document.getElementById('power-text-display'),
        alphaTextDisplay: document.getElementById('alpha-text-display'),
        sidesTextDisplay: document.getElementById('sides-text-display'),
        piContainer: document.getElementById('pi-container'),
        pooledPi: document.getElementById('pooled-pi'),
        pooledPowerPerGroup: document.getElementById('pooled-power-per-group')
    };
    let previousSettings = window.AnalysisSettings?.get() || {};
    window.addEventListener('analysissettingsready', () => {
        previousSettings = window.AnalysisSettings.get();
        updateBaselineIncidence();
    });
    window.addEventListener('analysissettingschange', () => {
        analysisSequence += 1; // Discard responses generated using earlier settings.
        const settings = window.AnalysisSettings.get();
        const preprintSourceChanged = settings.include_preprints !== previousSettings.include_preprints;
        const populationChanged = settings.sex !== previousSettings.sex;
        const baselineChanged = ['age', 'years', 'race', 'baseline_source', 'manual_risk_percent']
            .some(field => settings[field] !== previousSettings[field]);
        previousSettings = settings;
        // A sex change can require estimates excluded by the previous analysis.
        if ((populationChanged || preprintSourceChanged) && (allStudies.length
                || (preprintSourceChanged && selectedDiseaseValue() && selectedExposureValue())
                || (elements.loading && !elements.loading.classList.contains('hidden')))) {
            runAnalysis();
            return;
        }
        updateBaselineIncidence();
        if (currentStudies.length) {
            refreshCaseSelection(baselineChanged && Number(elements.filterMinCases?.value) > 0);
            if (elements.updateBtn) {elements.updateBtn.disabled = false;elements.updateBtn.click();}
        } else if (elements.loading && !elements.loading.classList.contains('hidden')) runAnalysis();
    });


    function hasSelectedStudyRows() {
        return Array.from(document.querySelectorAll('.study-checkbox')).some((checkbox) => checkbox.checked && !checkbox.disabled);
    }

    function clearAnalysisPlots() {
        [elements.forestPlot, elements.funnelPlot, elements.baujatPlot].forEach((plot) => {
            if (!plot) return;
            plot.removeAttribute('src');
            plot.style.display = 'none';
        });
        if (elements.influenceSection) elements.influenceSection.classList.add('hidden');
        if (elements.looTbody) elements.looTbody.innerHTML = '';
        lastPlotLocale = null;
    }

    let exposures = [];
    let diseaseScopes = [];

    function selectedExposureValue() {
        if (!elements.exposure) return '';
        const stored = elements.exposure.dataset.canonicalExposure;
        if (stored) return stored;
        const visibleValue = elements.exposure.value.trim();
        const resolved = exposures.find((exposure) => (
            exposure.toLowerCase() === visibleValue.toLowerCase()
            || uiText(exposure).toLowerCase() === visibleValue.toLowerCase()
        ));
        return resolved || visibleValue;
    }

    function setSelectedExposure(canonicalExposure) {
        if (!elements.exposure) return;
        const canonical = String(canonicalExposure || '').trim();
        if (!canonical) {
            delete elements.exposure.dataset.canonicalExposure;
            elements.exposure.value = '';
            return;
        }
        elements.exposure.dataset.canonicalExposure = canonical;
        elements.exposure.value = uiText(canonical);
    }

    function selectedDiseaseValue() {
        return elements.disease ? elements.disease.value : '';
    }

    function localizedAnalysisLabel(value) {
        const raw = String(value || '').trim();
        if (!raw) return raw;
        const normalized = raw.replace(/_/g, ' ').replace(/\s+/g, ' ').trim();
        const exposureMatch = exposures.find((exposure) => (
            exposure.toLowerCase() === normalized.toLowerCase()
        ));
        if (exposureMatch) return uiText(exposureMatch);
        const candidates = [raw, normalized];
        if (normalized) {
            candidates.push(normalized.charAt(0).toUpperCase() + normalized.slice(1).toLowerCase());
        }
        for (const candidate of candidates) {
            const translated = uiText(candidate);
            if (translated !== candidate) return translated;
        }
        return normalized;
    }

    function localizedList(sourceLabels) {
        const labels = sourceLabels.map(label => uiText(label));
        try {
            return new Intl.ListFormat(uiLocale(), {
                style: 'long',
                type: 'conjunction'
            }).format(labels);
        } catch (error) {
            return labels.join(', ');
        }
    }

    function localizedComparisonValue(raw) {
        const normalized = raw.toLowerCase().replace(/[_-]+/g, ' ').replace(/\s+/g, ' ');
        const hasContrast = /\b(?:versus|vs\.?|compared (?:with|to))\b/.test(normalized);

        if (/\bhighest\b.*\blowest\b|\blowest\b.*\bhighest\b/.test(normalized)) {
            if (/\bquintile\b/.test(normalized)) return uiText('Highest versus lowest quintile');
            if (/\bquartile\b/.test(normalized)) return uiText('Highest versus lowest quartile');
            if (/\btertile\b/.test(normalized)) return uiText('Highest versus lowest tertile');
            return uiText('Highest versus lowest exposure');
        }
        if (/\b(?:higher|high)\b.*\b(?:lower|low)\b|\b(?:lower|low)\b.*\b(?:higher|high)\b/.test(normalized)) {
            return uiText('Higher versus lower exposure');
        }
        if (/\bever\b.*\bnever\b|\bnever\b.*\bever\b/.test(normalized)) {
            return uiText('Ever versus never exposed');
        }
        if (/\byes\b.*\bno\b|\bno\b.*\byes\b/.test(normalized)) {
            return uiText('Yes versus no');
        }
        if (
            hasContrast
            && /\b(?:use|users?|intake|consumption|drinkers?|supplementation|exposure)\b/.test(normalized)
            && /\b(?:no|none|non ?users?|non ?use|nondrinkers?|abstainers?|unexposed)\b/.test(normalized)
        ) {
            return uiText('Exposure versus no exposure');
        }
        if (/\b(?:continuous|per)\b|\b(?:increment|increase|decrease|standard deviation|sd)\b/.test(normalized)) {
            return uiText('Per-unit increase in exposure');
        }
        if (hasContrast && /\d/.test(normalized)) return uiText('Quantitative exposure contrast');
        return uiText('Other reported exposure contrast');
    }

    function localizedDesignValue(raw) {
        const normalized = raw.toLowerCase().replace(/[_-]+/g, ' ').replace(/\s+/g, ' ');
        if (/\b(?:randomi[sz]ed|rct)\b/.test(normalized)) return uiText('Randomized controlled trial');
        if (/\bclinical trial\b/.test(normalized)) return uiText('Clinical trial');
        if (/\becological\b.*\bcross sectional\b/.test(normalized)) return uiText('Ecological cross-sectional study');
        if (/\bcross sectional\b/.test(normalized)) return uiText('Cross-sectional study');
        if (/\bprospective\b.*\bcase cohort\b/.test(normalized)) return uiText('Prospective case-cohort study');
        if (/\bcase cohort\b/.test(normalized)) return uiText('Case-cohort study');
        if (/\bnested\b.*\bcase control\b/.test(normalized)) return uiText('Nested case-control study');
        if (/\bpopulation based\b.*\bcase control\b/.test(normalized)) return uiText('Population-based case-control study');
        if (/\bhospital based\b.*\bcase control\b/.test(normalized)) return uiText('Hospital-based case-control study');
        if (/\bmatched\b.*\bcase control\b/.test(normalized)) return uiText('Matched case-control study');
        if (/\bcase control\b/.test(normalized)) return uiText('Case-control study');
        if (/\bregistry based\b.*\bcohort\b/.test(normalized)) return uiText('Registry-based cohort study');
        if (/\bretrospective\b.*\bcohort\b/.test(normalized)) return uiText('Retrospective cohort study');
        if (/\bprospective\b.*\bcohort\b/.test(normalized)) return uiText('Prospective cohort study');
        if (/\bcohort\b/.test(normalized)) return uiText('Cohort study');
        if (/\bpooled\b|\bconsortium\b|\bmeta analysis\b/.test(normalized)) return uiText('Pooled observational analysis');
        return uiText('Other study design');
    }

    function localizedTimingValue(raw) {
        const normalized = raw.toLowerCase().replace(/[_-]+/g, ' ').replace(/\s+/g, ' ');
        if (/\b(?:not reported|unknown|unclear|not specified)\b/.test(normalized)) return uiText('Not reported');
        if (/\b(?:retrospective|recalled|after diagnosis|postdiagnos)\b/.test(normalized)) {
            return uiText('Retrospective assessment');
        }
        if (/\b(?:at diagnosis|newly diagnosed|pathological diagnosis|at interview after diagnosis)\b/.test(normalized)) {
            return uiText('Assessment at diagnosis');
        }
        if (/\b(?:prediagnostic|baseline|before diagnosis|prior to diagnosis|before incident|before cancer)\b/.test(normalized)) {
            return uiText('Prediagnostic / baseline assessment');
        }
        if (/\b(?:follow up|followup|enrollment|recruitment|incident cancer|prospective)\b/.test(normalized)) {
            return uiText('Assessment during follow-up');
        }
        if (/\b(?:19|20)\d{2}\b|\b(?:january|february|march|april|may|june|july|august|september|october|november|december)\b/.test(normalized)) {
            return uiText('Study-period assessment');
        }
        return uiText('Timing reported in source study');
    }

    function localizedContinentValue(raw) {
        const regionPatterns = [
            ['Western Australia', /\bwestern australia\b/i],
            ['Latin America', /\blatin america\b/i],
            ['North America', /\bnorth america\b/i],
            ['South America', /\bsouth america\b/i],
            ['Middle East', /\bmiddle east\b/i],
            ['Europe', /\beurope\b/i],
            ['Africa', /\bafrica\b/i],
            ['Asia', /\basia\b/i],
            ['Australia', /\baustralia\b/i],
            ['Oceania', /\boceania\b/i]
        ];
        const regions = regionPatterns
            .filter(([, pattern]) => pattern.test(raw))
            .map(([label]) => label)
            .filter((label, index, labels) => (
                labels.indexOf(label) === index
                && !(label === 'Australia' && labels.includes('Western Australia'))
            ));
        if (regions.length) return localizedList(regions);
        if (/\binternational\b|\bmulti[- ]?continent\b/i.test(raw)) return uiText('International');
        return uiText('International / other region');
    }

    function localizedEthnicityValue(raw) {
        const ethnicityPatterns = [
            ['Middle Eastern / North African', /\b(?:middle eastern|north african|mena)\b/i],
            ['Hispanic / Latino', /\b(?:hispanic|latino|latina|latinx)\b/i],
            ['Black / African ancestry', /\b(?:black|african(?: american)?|afro)\b/i],
            ['White / Caucasian', /\b(?:white|caucasian|european ancestry)\b/i],
            ['Asian', /\b(?:asian|east asian|south asian|southeast asian)\b/i],
            ['Indigenous', /\b(?:indigenous|aboriginal|native american|first nations)\b/i]
        ];
        if (/\b(?:not reported|unknown|unclear|not specified)\b/i.test(raw)) return uiText('Not reported');
        if (/\b(?:mixed|multiple|multiethnic|diverse)\b/i.test(raw)) return uiText('Mixed / multiple ethnicities');
        const groups = ethnicityPatterns.filter(([, pattern]) => pattern.test(raw)).map(([label]) => label);
        return groups.length ? localizedList(groups) : uiText('Other / unspecified ethnicity');
    }

    function exposureMeasurementGroup(value) {
        // Also accept subtype codes from previously saved responses.
        const code = String(value || 'unclear').trim().toLowerCase().replace(/[ _-]+/g, '_');
        if (['dietary_intake', 'dietary', 'food', 'food_intake', 'beverage', 'beverage_intake',
             'supplement', 'supplements', 'supplement_intake', 'supplementation', 'total_intake'].includes(code)) return 'dietary_intake';
        if (['human_biospecimen', 'biospecimen', 'biomarker', 'serum', 'plasma', 'blood', 'urine', 'tissue'].includes(code)) return 'human_biospecimen';
        return 'unclear';
    }

    function localizedExposureMeasurementValue(raw) {
        const group = exposureMeasurementGroup(raw);
        if (group === 'dietary_intake') return uiText('Dietary intake or supplement only');
        if (group === 'human_biospecimen') return uiText('Human biospecimen');
        return uiText('Unclear');
    }

    function localizedStudyValue(value, field = '') {
        const raw = String(value === undefined || value === null ? '-' : value).trim() || '-';
        if (field === 'exposure_measurement_type') return localizedExposureMeasurementValue(raw);
        if (raw === '-' || uiLocale() === 'en') return raw;
        const exact = uiText(raw);
        if (exact !== raw) return exact;

        const normalizedField = String(field).toLowerCase();
        if (normalizedField === 'comparison_type' || normalizedField === 'comparison') return localizedComparisonValue(raw);
        if (normalizedField === 'design') return localizedDesignValue(raw);
        if (normalizedField === 'timing') return localizedTimingValue(raw);
        if (normalizedField === 'continent' || normalizedField === 'location') return localizedContinentValue(raw);
        if (normalizedField === 'ethnicity') return localizedEthnicityValue(raw);
        return uiText('Not reported');
    }

    function headlineDirection(measure, increased) {
        if (measure === 'OR') return uiText(increased ? 'increased odds' : 'decreased odds');
        if (measure === 'HR') return uiText(increased ? 'increased hazard' : 'decreased hazard');
        return uiText(increased ? 'increased risk' : 'decreased risk');
    }

    function resultsDirection(measure, increased) {
        if (measure === 'OR') return uiText(increased ? 'higher odds' : 'lower odds');
        if (measure === 'HR') return uiText(increased ? 'higher hazard' : 'lower hazard');
        return uiText(increased ? 'higher risk' : 'lower risk');
    }

    function heterogeneityInterpretation(i2, includeBetweenStudy) {
        let level;
        let implication;
        if (i2 < 25) {
            level = includeBetweenStudy ? 'low between-study heterogeneity' : 'low heterogeneity';
            implication = 'indicating consistent findings across the included studies';
        } else if (i2 < 50) {
            level = includeBetweenStudy ? 'moderate between-study heterogeneity' : 'moderate heterogeneity';
            implication = 'suggesting some variability in the results across studies';
        } else if (i2 < 75) {
            level = includeBetweenStudy ? 'substantial between-study heterogeneity' : 'substantial heterogeneity';
            implication = 'reflecting considerable variability across studies';
        } else {
            level = includeBetweenStudy ? 'very high between-study heterogeneity' : 'very high heterogeneity';
            implication = 'reflecting highly inconsistent results across studies';
        }
        return { level: uiText(level), implication: uiText(implication) };
    }

    function renderHeadlineInterpretation(measure, es) {
        if (!elements.interpretation || !lastHeadlineData || !lastHeadlineData.interpretation) return;
        const original = String(lastHeadlineData.interpretation);
        if (/statistically significant/i.test(original)) {
            const isSignificant = !/not statistically significant/i.test(original);
            if (!isSignificant) {
                elements.interpretation.textContent = uiText('Not statistically significant');
                return;
            }
            const increased = /increased/i.test(original) || (!/decreased/i.test(original) && es > 1);
            elements.interpretation.textContent = uiText('Statistically significant ({direction})', {
                direction: headlineDirection(measure, increased)
            });
            return;
        }
        elements.interpretation.textContent = uiText(original);
    }

    function renderResultsInterpretation(measure, es, low, upp) {
        if (!elements.resultsInterpretation || !lastHeadlineData) return;
        const original = String(lastHeadlineData.results_interpretation || '');
        elements.resultsInterpretation.style.display = original ? 'block' : 'none';
        if (!original) {
            elements.resultsInterpretation.textContent = '';
            return;
        }
        if (!/^The pooled analysis of \d+ studies yielded/i.test(original)) {
            elements.resultsInterpretation.textContent = uiText(original);
            return;
        }
        const i2 = Number(lastHeadlineData.i2);
        if (![es, low, upp, i2].every(Number.isFinite)) {
            elements.resultsInterpretation.textContent = uiText(original);
            return;
        }
        const countMatch = original.match(/^The pooled analysis of (\d+) studies/i);
        const count = countMatch ? countMatch[1] : String(lastHeadlineStudyCount || '');
        const isSignificant = !/indicating no statistically significant association/i.test(original);
        const increased = es > 1;
        const exposure = localizedAnalysisLabel(
            lastAnalysisContext ? lastAnalysisContext.exposure : selectedExposureValue()
        );
        const disease = localizedAnalysisLabel(
            lastAnalysisContext ? lastAnalysisContext.disease : selectedDiseaseValue()
        );
        const common = {
            count,
            estimate: es.toFixed(2),
            low: low.toFixed(2),
            high: upp.toFixed(2),
            exposure,
            disease,
            i2: i2.toFixed(2)
        };
        if (isSignificant) {
            const heterogeneity = heterogeneityInterpretation(i2, true);
            common.direction = resultsDirection(measure, increased);
            common.heterogeneity = heterogeneity.level;
            common.implication = heterogeneity.implication;
            const template = i2 >= 50
                ? 'The pooled analysis of {count} studies yielded an overall effect size of {estimate} (95% CI: {low}–{high}), suggesting that {exposure} is associated with a {direction} of {disease}. However, this association should be interpreted with caution, as there was {heterogeneity} (I² = {i2}%), {implication}.'
                : 'The pooled analysis of {count} studies yielded an overall effect size of {estimate} (95% CI: {low}–{high}), suggesting that {exposure} is associated with a {direction} of {disease}. These findings were supported by {heterogeneity} (I² = {i2}%), {implication}.';
            elements.resultsInterpretation.textContent = uiText(template, common);
            return;
        }
        const heterogeneity = heterogeneityInterpretation(i2, false);
        common.relationship = uiText(increased ? 'positive' : 'inverse');
        common.heterogeneity = heterogeneity.level;
        common.implication = heterogeneity.implication;
        elements.resultsInterpretation.textContent = uiText(
            'The pooled analysis of {count} studies yielded an effect size of {estimate} (95% CI: {low}–{high}), indicating no statistically significant association between {exposure} and {disease}. Although the point estimate suggests a potential {relationship} relationship, the confidence interval includes the null. These findings were accompanied by {heterogeneity} (I² = {i2}%), {implication}.',
            common
        );
    }

    function renderFunnelInterpretation() {
        if (!elements.funnelInterpretation || !lastHeadlineData) return;
        const original = String(lastHeadlineData.funnel_interpretation || '');
        if (!original || /^no interpretation available\.?$/i.test(original)) {
            elements.funnelInterpretation.textContent = uiText('No interpretation available.');
            return;
        }
        const hasStudyCount = lastHeadlineStudyCount !== null
            && Number.isFinite(Number(lastHeadlineStudyCount));
        const studyCount = Number(lastHeadlineStudyCount);
        const hasEggerP = lastHeadlineData.eggers_p !== null
            && lastHeadlineData.eggers_p !== undefined
            && String(lastHeadlineData.eggers_p).trim() !== ''
            && Number.isFinite(Number(lastHeadlineData.eggers_p));
        const exposure = localizedAnalysisLabel(
            lastAnalysisContext ? lastAnalysisContext.exposure : selectedExposureValue()
        );
        const disease = localizedAnalysisLabel(
            lastAnalysisContext ? lastAnalysisContext.disease : selectedDiseaseValue()
        );
        if (hasStudyCount && studyCount < 10) {
            elements.funnelInterpretation.textContent = uiText(
                'Egger’s test was not performed because fewer than 10 studies were available. With a small number of studies, the test generally has insufficient power to reliably detect funnel plot asymmetry.'
            );
            return;
        }
        if (hasStudyCount && !hasEggerP) {
            elements.funnelInterpretation.textContent = uiText(
                'Egger’s test could not be reliably estimated for this meta-analysis.'
            );
            return;
        }
        if (hasStudyCount && hasEggerP) {
            const p = Number(lastHeadlineData.eggers_p).toFixed(4);
            const template = Number(lastHeadlineData.eggers_p) < 0.05
                ? 'Egger’s test indicates significant funnel plot asymmetry (p={p}) for the meta-analysis of {exposure} and {disease}. This finding suggests the presence of small-study effects, which may arise from publication bias or other sources of heterogeneity related to study size. The pooled estimate should therefore be interpreted with appropriate caution.'
                : 'Egger’s test does not indicate significant funnel plot asymmetry (p={p}) for the meta-analysis of {exposure} and {disease}. There is no statistical evidence of small-study effects based on this test, although the absence of significance does not rule out publication bias.';
            elements.funnelInterpretation.textContent = uiText(template, {
                p, exposure, disease
            });
            return;
        }
        let match = original.match(
            /^Egger's test indicates no significant funnel plot asymmetry \(p=([^)]*)\)\. The distribution of studies appears symmetric, suggesting a lower risk of publication bias\.$/i
        );
        if (match) {
            elements.funnelInterpretation.textContent = uiText(
                "Egger's test indicates no significant funnel plot asymmetry (p={p}). The distribution of studies appears symmetric, suggesting a lower risk of publication bias.",
                { p: match[1] }
            );
            return;
        }
        match = original.match(
            /^The significant funnel plot asymmetry \(Egger's p=([^)]*)\) indicates substantial publication bias in this meta-analysis on (.+) and (.+)\. This specific pattern suggests that smaller studies with smaller or null effects may be underrepresented, compromising the reliability of the pooled estimate and potentially leading to an overestimation of the true association\.$/i
        );
        if (match) {
            elements.funnelInterpretation.textContent = uiText(
                "The significant funnel plot asymmetry (Egger's p={p}) indicates substantial publication bias in this meta-analysis on {exposure} and {disease}. This specific pattern suggests that smaller studies with smaller or null effects may be underrepresented, compromising the reliability of the pooled estimate and potentially leading to an overestimation of the true association.",
                {
                    p: match[1],
                    exposure: localizedAnalysisLabel(match[2]),
                    disease: localizedAnalysisLabel(match[3])
                }
            );
            return;
        }
        match = original.match(/^Egger's test p-value: (.+)\.$/i);
        if (match) {
            elements.funnelInterpretation.textContent = uiText("Egger's test p-value: {p}.", { p: match[1] });
            return;
        }
        match = original.match(/^Formal Egger's testing requires at least (\d+) eligible studies\.$/i);
        if (match) {
            elements.funnelInterpretation.textContent = uiText(
                "Formal Egger's testing requires at least {count} eligible studies.",
                { count: match[1] }
            );
            return;
        }
        match = original.match(/^Egger’s test is generally not recommended when fewer than (\d+) studies are available\.$/i);
        if (match) {
            elements.funnelInterpretation.textContent = uiText(
                'Egger’s test is generally not recommended when fewer than {count} studies are available.',
                { count: match[1] }
            );
            return;
        }
        if (/^Insufficient studies to perform formal publication bias testing\.$/i.test(original)) {
            elements.funnelInterpretation.textContent = uiText('Insufficient studies to perform formal publication bias testing.');
            return;
        }
        if (/^Egger's test could not be estimated from the available studies\.$/i.test(original)) {
            elements.funnelInterpretation.textContent = uiText("Egger's test could not be estimated from the available studies.");
            return;
        }
        elements.funnelInterpretation.textContent = uiText(original);
    }

    window.addEventListener('metagut:languagechange', () => {
        const renderedCheckboxes = Array.from(document.querySelectorAll('.study-checkbox'));
        const selectedStudySnapshot = renderedCheckboxes.length
            ? new Set(renderedCheckboxes.filter((checkbox) => checkbox.checked && !checkbox.disabled).map((checkbox) => (
                currentStudies[Number(checkbox.dataset.index)]
            )))
            : null;
        if (elements.exposure) {
            const canonical = elements.exposure.dataset.canonicalExposure;
            if (canonical) setSelectedExposure(canonical);
            if (elements.exposureOptions) {
                const optionsWereOpen = elements.exposureOptions.style.display === 'block';
                elements.exposure.dispatchEvent(new Event('input'));
                if (!optionsWereOpen) elements.exposureOptions.style.display = 'none';
            }
        }
        if (diseaseScopes.length) initializeDiseaseScopeSelector({ scopes: diseaseScopes });
        if (elements.updateBtn) {
            elements.updateBtn.textContent = uiText(elements.updateBtn.disabled ? 'Updating...' : 'Update Analysis');
        }
        if (currentStudies.length) renderStudiesTable(selectedStudySnapshot);
        applyResultMeasureTransformation();
        renderFunnelInterpretation();
        if (lastUpdatedValue !== null) updateLastUpdated(lastUpdatedValue);
        const hasNoSelectedStudies = selectedStudySnapshot instanceof Set
            && selectedStudySnapshot.size === 0;
        if (hasNoSelectedStudies) {
            pendingLocalePlotRefresh = false;
            clearAnalysisPlots();
        }
        const hasVisibleAnalysis = Boolean(
            lastHeadlineData
            && selectedStudySnapshot
            && selectedStudySnapshot.size > 0
            && elements.results
            && !elements.results.classList.contains('hidden')
            && elements.updateBtn
            && lastPlotLocale !== uiLocale()
        );
        if (hasVisibleAnalysis) {
            if (elements.updateBtn.disabled) {
                pendingLocalePlotRefresh = true;
            } else {
                window.setTimeout(() => elements.updateBtn.click(), 0);
            }
        }
    });

    // Verify critical elements
    for (const [name, el] of Object.entries(elements)) {
        if (!el && !['stageFilterContainer', 'funnelPlot'].includes(name)) {
            console.warn(`Critical element missing: ${name}`);
        }
    }

    // Initialize Last Updated - removed default call to avoid showing current time on load

    // Toggle Stage Filter
    function toggleStageFilter() {
        if (!elements.outcome || !elements.stageFilterContainer) return;
        const outcome = elements.outcome.value;
        if (outcome === 'Incidence') {
            elements.stageFilterContainer.classList.add('hidden');
            elements.stageFilterContainer.style.display = 'none';
        } else {
            elements.stageFilterContainer.classList.remove('hidden');
            elements.stageFilterContainer.style.display = 'block';
        }
    }

    if (elements.outcome) {
        elements.outcome.addEventListener('change', toggleStageFilter);
        toggleStageFilter();
    }

    // Exposure Input Handling
    if (elements.exposure) {
        setSelectedExposure(new URL(location.href).searchParams.get('exposure') || 'Vitamin A');

        let synonymsMap = {}; // { "soy": {core: "...", downstream: "..."}, ... }
        let isReadOnly = false;
        let cachedExposures = [];

        function safePathComponent(val) {
            return (val || '').toLowerCase()
                .replace(/[^a-z0-9._-]/g, '_')
                .replace(/_+/g, '_')
                .replace(/(^_|_$)/g, '');
        }

        try {
            const [expRes, synRes, configRes, diseaseRes] = await Promise.all([
                fetch('/api/exposures'),
                fetch('/api/synonyms'),
                fetch('/api/config'),
                fetch('/api/disease-scopes')
            ]);
            if (expRes.ok) exposures = await expRes.json();
            if (synRes.ok) synonymsMap = await synRes.json();
            if (diseaseRes.ok) {
                const diseasePayload = await diseaseRes.json();
                diseaseScopes = Array.isArray(diseasePayload.scopes) ? diseasePayload.scopes : [];
                initializeDiseaseScopeSelector({ scopes: diseaseScopes });
            } else if (elements.diseaseTriggerLabel) {
                elements.diseaseTriggerLabel.textContent = uiText('Disease scopes unavailable');
            }
            if (configRes.ok) {
                const configData = await configRes.json();
                isReadOnly = configData.read_only;
                cachedExposures = configData.cached_exposures;
                if (configData.last_updated) {
                    updateLastUpdated(configData.last_updated);
                }
            }
        } catch (e) {
            console.error("Error fetching application data:", e);
            if (elements.diseaseTriggerLabel) {
                elements.diseaseTriggerLabel.textContent = uiText('Esophagus cancer');
            }
        }

        if (isReadOnly) {
            // When results exist, limit the read-only picker to available evidence.
            // During a clean rebuild, keep the catalog visible even though analysis is disabled.
            if (cachedExposures.length > 0) {
                exposures = exposures.filter(e => {
                    const safeE = safePathComponent(e);
                    return cachedExposures.some(cached => {
                        const safeCached = safePathComponent(cached);
                        return safeE === safeCached || safeCached.includes(safeE) || safeE.includes(safeCached);
                    });
                });
            }

            // Show Read-Only banner
            const banner = document.getElementById('read-only-banner');
            function updateLibraryNotice() {
                if (banner) banner.classList.toggle('hidden', cachedExposures.length > 0 || elements.disease?.dataset.nonmalignant === 'true');
            }
            updateLibraryNotice();
            elements.disease?.addEventListener('change', updateLibraryNotice);

        }

        // Show synonyms for current exposure value on load
        setSelectedExposure(selectedExposureValue() || 'Vitamin A');
        updateSynonymsBox(selectedExposureValue());

        // Toggle listener
        const downstreamToggle = document.getElementById('use-downstream-toggle');
        if (downstreamToggle) {
            downstreamToggle.addEventListener('change', () => {
                useDownstream = downstreamToggle.checked;
                updateSynonymsBox(selectedExposureValue());
            });
        }

        function getSynEntry(val) {
            const lc = (val || '').toLowerCase().trim();
            // 1. Direct match with key
            let matchKey = Object.keys(synonymsMap).find(k => k.toLowerCase() === lc);
            
            // 2. Resolve to canonical key if the value is listed inside any core synonym list
            if (!matchKey) {
                matchKey = Object.keys(synonymsMap).find(k => {
                    const entry = synonymsMap[k];
                    if (!entry || !entry.core) return false;
                    const coreTerms = entry.core.split(',').map(t => t.trim().toLowerCase());
                    return coreTerms.includes(lc);
                });
            }
            
            // 3. Fallback to substring matching
            if (!matchKey) {
                matchKey = Object.keys(synonymsMap).find(k => lc.includes(k.toLowerCase()) || k.toLowerCase().includes(lc));
            }
            
            if (!matchKey) return null;
            const entry = synonymsMap[matchKey];
            // Handle both legacy flat string and new dict format
            if (typeof entry === 'string') return { core: entry, downstream: '' };
            return entry;
        }

        function cleanAndNormalizeTerms(terms, val) {
            const seen = new Set();
            const result = [];
            
            // Helper to clean apostrophes and trim
            const clean = (s) => (s || '').replace(/[’â€™Ã¢â‚¬â„¢]/g, "'").trim().toLowerCase();
            const valClean = clean(val);
            
            terms.forEach(term => {
                const cleaned = clean(term);
                if (!cleaned || cleaned === valClean || seen.has(cleaned)) {
                    return;
                }
                seen.add(cleaned);
                
                // Capitalize the term nicely for display
                let formatted = term.split(' ').map(w => w.charAt(0).toUpperCase() + w.slice(1)).join(' ');
                
                // Keep some special acronyms uppercase
                if (formatted.toLowerCase() === '5-htp') formatted = '5-HTP';
                else if (formatted.toLowerCase() === 'bcaas') formatted = 'BCAAs';
                else if (formatted.toLowerCase() === 'cbd') formatted = 'CBD';
                else if (formatted.toLowerCase() === 'hmb') formatted = 'HMB';
                else if (formatted.toLowerCase() === 'msm') formatted = 'MSM';
                else if (formatted.toLowerCase() === 'nac') formatted = 'NAC';
                
                result.push(formatted);
            });
            
            return result;
        }

        function updateSynonymsBox(val) {
            if (!elements.synonymsBox || !elements.synonymsPills) return;
            const entry = getSynEntry(val);
            if (!entry && !val) {
                elements.synonymsBox.style.display = 'none';
                return;
            }
            
            const canonicalVal = val.trim();
            const primaryVal = uiText(canonicalVal);
            const rawSynonyms = entry && entry.core ? entry.core.split(',') : [];
            const cleanedSynonyms = cleanAndNormalizeTerms(rawSynonyms, canonicalVal)
                .filter(term => term.toLocaleLowerCase() !== primaryVal.toLocaleLowerCase());
            const coreTerms = [primaryVal].concat(cleanedSynonyms);
            
            const rawDownstream = entry && entry.downstream ? entry.downstream.split(',') : [];
            const downstreamTerms = cleanAndNormalizeTerms(rawDownstream, canonicalVal);
            const rawExcluded = entry && entry.excluded ? entry.excluded.split(',') : [];
            const excludedTerms = cleanAndNormalizeTerms(rawExcluded, canonicalVal);

            const corePills = coreTerms.map((t, i) => `<span style="
                display:inline-block; padding: 3px 10px; border-radius: 20px;
                font-size: 0.8rem; font-weight: ${i === 0 ? 700 : 400};
                background: rgba(var(--primary-rgb), ${i === 0 ? '0.15' : '0.06'});
                border: 1px solid rgba(var(--primary-rgb), ${i === 0 ? '0.45' : '0.2'});
                color: #333;
            ">${t}</span>`).join('');

            const downstreamPills = downstreamTerms.map(t => `<span style="
                display:inline-block; padding: 3px 10px; border-radius: 20px;
                font-size: 0.8rem; font-weight: 400;
                background: ${useDownstream ? 'rgba(100,100,100,0.07)' : 'rgba(200,200,200,0.07)'};
                border: 1px solid rgba(150,150,150,${useDownstream ? '0.35' : '0.15'});
                color: ${useDownstream ? '#555' : '#aaa'};
                text-decoration: ${useDownstream ? 'none' : 'line-through'};
            ">${t}</span>`).join('');

            const excludedPills = excludedTerms.map(t => `<span style="
                display:inline-block; padding: 3px 10px; border-radius: 20px;
                font-size:0.8rem; font-weight:400;
                background:rgba(153,27,27,0.05); border:1px solid rgba(153,27,27,0.2);
                color:#991b1b; text-decoration:line-through;
            ">${t}</span>`).join('');

            const groupLabel = (source) => `<span style="font-size:0.7rem;color:#777;align-self:center;padding:0 4px;">${uiText(source)}</span>`;
            const relatedGroup = downstreamPills ? groupLabel('Related — screened separately:') + downstreamPills : '';
            const excludedGroup = excludedPills ? groupLabel('Excluded:') + excludedPills : '';

            elements.synonymsPills.innerHTML = [corePills, relatedGroup, excludedGroup].filter(Boolean).join('<span style="font-size:0.7rem;color:#999;align-self:center;padding:0 4px;">|</span>');
            elements.synonymsBox.style.display = (coreTerms.length > 0 || downstreamTerms.length > 0 || excludedTerms.length > 0) ? 'block' : 'none';
        }

        function getDropdownMatches(val) {
            if (!val) return exposures.map(e => ({ label: uiText(e), value: e, hint: null }));

            const lc = val.toLowerCase();
            const results = [];
            const seen = new Set();

            exposures.forEach(exp => {
                if (exp.toLowerCase().includes(lc) || uiText(exp).toLowerCase().includes(lc)) {
                    results.push({ label: uiText(exp), value: exp, hint: null });
                    seen.add(exp.toLowerCase());
                }
            });

            // Also match against synonyms
            Object.entries(synonymsMap).forEach(([key, entry]) => {
                if (!entry) return;
                const synStr = typeof entry === 'string' ? entry : [entry.core, entry.downstream].filter(Boolean).join(',');
                const syns = synStr.split(',').map(s => s.trim()).filter(Boolean);
                const matchedSyn = syns.find(s => s.toLowerCase().includes(lc));
                if (!matchedSyn) return;

                // Find the canonical exposure name (case-insensitive key match)
                const canonical = exposures.find(e => e.toLowerCase() === key.toLowerCase()) || key;
                if (!seen.has(canonical.toLowerCase())) {
                    results.push({ label: uiText(canonical), value: canonical, hint: matchedSyn });
                    seen.add(canonical.toLowerCase());
                }
            });

            return results;
        }

        elements.exposure.addEventListener('input', () => {
            const val = elements.exposure.value;
            const storedCanonical = elements.exposure.dataset.canonicalExposure;
            if (storedCanonical && val !== uiText(storedCanonical)) {
                delete elements.exposure.dataset.canonicalExposure;
            }
            updateSynonymsBox(selectedExposureValue());
            const matches = getDropdownMatches(val.toLowerCase ? val : val);

            if (elements.exposureOptions) {
                elements.exposureOptions.innerHTML = '';
                if (matches.length > 0) {
                    matches.forEach(match => {
                        const div = document.createElement('div');
                        if (match.hint) {
                            div.innerHTML = `${match.label} <span class="notranslate" translate="no" style="font-size:0.8em; opacity:0.65; font-style:italic;">— ${match.hint}</span>`;
                        } else {
                            div.textContent = match.label;
                        }
                        div.addEventListener('click', () => {
                            setSelectedExposure(match.value);
                            elements.exposureOptions.style.display = 'none';
                            updateSynonymsBox(match.value);
                        });
                        elements.exposureOptions.appendChild(div);
                    });
                    elements.exposureOptions.style.display = 'block';
                } else {
                    elements.exposureOptions.style.display = 'none';
                }
            }
        });

        elements.exposure.addEventListener('focus', () => {
            elements.exposure.dispatchEvent(new Event('input'));
        });

        document.addEventListener('click', (e) => {
            if (elements.exposureOptions && !elements.exposure.contains(e.target) && !elements.exposureOptions.contains(e.target)) {
                elements.exposureOptions.style.display = 'none';
            }
        });
    }

    // Select All Logic (Fixed Nesting)
    if (elements.selectAllCheckbox) {
        elements.selectAllCheckbox.addEventListener('change', (e) => {
            const checkboxes = document.querySelectorAll('.study-checkbox');
            checkboxes.forEach(cb => cb.checked = !cb.disabled && e.target.checked);
            if (!e.target.checked) {
                pendingLocalePlotRefresh = false;
                clearAnalysisPlots();
            }
        });
    }

    // Delegated Change Listener for Study Checkboxes
    document.addEventListener('change', (e) => {
        if (e.target && e.target.classList.contains('study-checkbox')) {
            if (elements.selectAllCheckbox) {
                const checkboxes = document.querySelectorAll('.study-checkbox:not(:disabled)');
                const checkedCount = Array.from(checkboxes).filter(cb => cb.checked).length;
                elements.selectAllCheckbox.checked = checkedCount > 0 && checkedCount === checkboxes.length;
                elements.selectAllCheckbox.indeterminate = checkedCount > 0 && checkedCount < checkboxes.length;
            }
            if (!hasSelectedStudyRows()) {
                pendingLocalePlotRefresh = false;
                clearAnalysisPlots();
            }
        }
    });

    function firstStudyValue(study, keys) {
        for (const key of keys) {
            const value = study[key];
            if (value !== undefined && value !== null && String(value).trim()) {
                return String(value).trim();
            }
        }
        return '';
    }

    function studyIdentifier(study, type) {
        const isPmcid = type === 'PMCID';
        const direct = firstStudyValue(study, isPmcid
            ? ['PMCID', 'pmcid', 'PMC ID', 'pmc_id']
            : ['PMID', 'pmid']);
        const searchable = [
            direct,
            study.Study,
            study.Reference,
            study.Link,
            study.full_text_url,
            study['Full Text Link']
        ].filter(Boolean).join(' ');
        if (isPmcid) {
            const match = searchable.match(/\bPMC\s*:?\s*(\d+)\b/i);
            if (match) return `PMC${match[1]}`;
            return /^\d+$/.test(direct) ? `PMC${direct}` : '';
        }
        if (direct) {
            const directMatch = direct.match(/\d+/);
            if (directMatch) return directMatch[0];
        }
        const match = searchable.match(/(?:\bPMID\s*:?\s*|pubmed\.ncbi\.nlm\.nih\.gov\/)(\d+)\b/i);
        return match ? match[1] : '';
    }

    function csvCell(value) {
        let text = value === undefined || value === null ? '' : String(value);
        if (/^[\s]*[=+@]/.test(text) || (/^[\s]*-/.test(text) && Number.isNaN(Number(text)))) {
            text = `'${text}`;
        }
        return `"${text.replace(/"/g, '""')}"`;
    }

    function exportStudiesToCsv() {
        if (!currentStudies.length) {
            alert(uiText('No studies to export.'));
            return;
        }
        const hasPreprints=currentStudies.some(study=>study.preprint_derived===true);
        const columns = [
            'Row', 'Include subexposures', 'Source Exposure', 'Selected', 'Study', 'PMID', 'PMCID', 'Effect Type', 'Effect Size',
            'Lower CI', 'Upper CI', 'Sample Size', 'Cases', 'Estimated Cases', 'Estimated Cases Method', 'Case Estimation Baseline', 'Minimum Cases',
            'Quality Score', 'VERIFY', 'Exclusion Flags', 'Article', 'Comparison',
            'Design', 'Timing', 'Continent', 'Ethnicity', 'Exposure Measurement', 'Source measurement', 'Journal', 'Year', 'Link',
            'Estimate sex', 'CI method', 'CI source p-value', '50/50 population RR', '50/50 lower CI', '50/50 upper CI', '50/50 baseline source',
            ...(hasPreprints ? ['Preprint-derived evidence','Preprint source ID','Preprint version','Preprint posted date','Preprint source SHA-256','Journal PMID anchor','Journal publication date anchor'] : [])
        ].map(column => uiText(column));
        const rows = currentStudies.map((study, index) => {
            const checkbox = document.querySelector(`.study-checkbox[data-index="${index}"]`);
            return [
                index + 1,
                window.includeSubexposures() ? 'Yes' : 'No',
                study.subexposure_source || study.source_exposure || study.direct_exposure || study['Direct Exposure'] || '',
                uiText(checkbox && checkbox.checked && !checkbox.disabled ? 'Yes' : 'No'),
                study.Study,
                studyIdentifier(study, 'PMID'),
                studyIdentifier(study, 'PMCID'),
                study['Effect Type'],
                study['Effect Size'],
                study['Lower CI'],
                study['Upper CI'],
                study.Participants || study['Sample Size'],
                study.Cases,
                study['Estimated Cases'],
                study['Estimated Cases Method'],
                study['Case Estimation'] ? JSON.stringify(study['Case Estimation']) : '',
                window.CaseCounts.minimum(elements.filterMinCases?.value),
                study['Quality Score'],
                study.verifications || 0,
                study.exclusion_flags || 0,
                study.Reference,
                localizedStudyValue(study.comparison_type, 'comparison_type'),
                localizedStudyValue(study.Design, 'design'),
                localizedStudyValue(study.Timing, 'timing'),
                localizedStudyValue(study.Continent, 'continent'),
                localizedStudyValue(study.Ethnicity || study.ethnicity || 'Not reported', 'ethnicity'),
                localizedStudyValue(study.exposure_measurement_type || 'unclear', 'exposure_measurement_type'),
                study.exposure_measurement_type_original ?? (study.exposure_measurement_overridden ? '' : study.exposure_measurement_type),
                study.Journal,
                study.Year,
                study.Link,
                study.estimate_sex, study.ci_verification_failed ? 'Unverified p-derived interval excluded' : study.ci_method,
                study.ci_source_p_value, study.sex_combination?.combined_rr, study.sex_combination?.ci_lower,
                study.sex_combination?.ci_upper, study.sex_combination?.baseline_source,
                ...(hasPreprints ? [study.preprint_derived===true ? 'Yes' : 'No',study.preprint_source?.id || '',study.preprint_source?.version || '',study.preprint_source?.posted_date || '',study.preprint_source?.source_sha256 || '',study.preprint_publication_anchor?.pmid || '',study.preprint_publication_anchor?.journal_publication_date || ''] : [])
            ];
        });
        const csv = [columns, ...rows].map(row => row.map(csvCell).join(',')).join('\r\n');
        const blob = new Blob([`\uFEFF${csv}`], { type: 'text/csv;charset=utf-8' });
        const scope = [selectedDiseaseValue(), selectedExposureValue()]
            .filter(Boolean)
            .join('_')
            .toLowerCase()
            .replace(/[^a-z0-9]+/g, '_')
            .replace(/^_+|_+$/g, '');
        const downloadUrl = URL.createObjectURL(blob);
        const anchor = document.createElement('a');
        anchor.href = downloadUrl;
        anchor.download = `metagut_extracted_studies${scope ? `_${scope}` : ''}.csv`;
        anchor.style.display = 'none';
        document.body.appendChild(anchor);
        anchor.click();
        anchor.remove();
        setTimeout(() => URL.revokeObjectURL(downloadUrl), 0);
    }

    // Select All / Export / Deselect All Buttons
    if (elements.selectAllBtn) {
        elements.selectAllBtn.addEventListener('click', () => {
            const checkboxes = document.querySelectorAll('.study-checkbox');
            checkboxes.forEach(cb => cb.checked = !cb.disabled);
            if (elements.selectAllCheckbox) {
                elements.selectAllCheckbox.checked = hasSelectedStudyRows();
                elements.selectAllCheckbox.indeterminate = false;
            }
        });
    }
    if (elements.exportStudiesBtn) {
        elements.exportStudiesBtn.addEventListener('click', exportStudiesToCsv);
    }
    if (elements.deselectAllBtn) {
        elements.deselectAllBtn.addEventListener('click', () => {
            const checkboxes = document.querySelectorAll('.study-checkbox');
            checkboxes.forEach(cb => cb.checked = false);
            if (elements.selectAllCheckbox) {
                elements.selectAllCheckbox.checked = false;
                elements.selectAllCheckbox.indeterminate = false;
            }
            pendingLocalePlotRefresh = false;
            clearAnalysisPlots();
        });
    }

    // Filtering
    if (elements.filterTiming) elements.filterTiming.addEventListener('change', applyFilters);
    if (elements.filterMinCases) elements.filterMinCases.addEventListener('input', refreshCaseSelection);
    if (elements.filterStage) elements.filterStage.addEventListener('change', applyFilters);
    if (elements.filterQuality) elements.filterQuality.addEventListener('change', applyFilters);
    if (elements.filterMeasure) elements.filterMeasure.addEventListener('change', applyFilters);
    if (elements.filterExposureType) {
        elements.filterExposureType.addEventListener('change', () => {
            applyFilters();
            if (elements.updateBtn) {
                elements.updateBtn.disabled = false;
                elements.updateBtn.click();
            }
        });
    }

    // Quality chooses inclusion; all grades remain visible for review.
    function selectedQualityFilter() {
        return elements.filterQuality ? elements.filterQuality.value : 'Moderate+';
    }

    function fairQualityRequested() {
        return selectedQualityFilter() === 'All';
    }

    function qualitySelectionRow(study) {
        if (!fairQualityRequested() || study.fair_quality_opt_in_available !== true) return study;
        // The server supplies only the fields its quality-only review permits.
        return { ...study, ...(study.fair_quality_selection_overrides || {}) };
    }

    function matchesQualitySelection(study) {
        const grade = String(study['Quality Score'] || '').trim().toLowerCase();
        if (grade === 'fair') return fairQualityRequested() && study.fair_quality_opt_in_available === true;
        if (selectedQualityFilter() === 'Good') return grade === 'good';
        return grade === 'good' || grade === 'moderate';
    }

    function applyFilters() {
        resetCohortSelectionForFilters();
        const timing = elements.filterTiming ? elements.filterTiming.value : 'All';
        const stage = elements.filterStage ? elements.filterStage.value : 'All';
        const measure = elements.filterMeasure ? elements.filterMeasure.value : 'All';
        const exposureType = elements.filterExposureType ? elements.filterExposureType.value : 'Anything';

        function matchesStudyDesign(study, selected) {
            const normalize = value => String(value || '').trim().toLowerCase()
                .replace(/[_\u2010-\u2015\u2212]/g, '-').replace(/\s+/g, ' ');
            const filter = normalize(selected);
            if (!filter || filter === 'all') return true;

            const design = normalize(study.Design);
            // An observational analysis within a trial retains its own recorded design.
            const trialPosition = design.search(/\b(?:rcts?|trials?)\b/);
            const observationalPosition = design.search(/\bobservational\b/);
            const observational = /\b(?:cohort|case[ -]?(?:control|referent)|cross[ -]?sectional|ecological|biomarker[ -]analysis)\b/.test(design) ||
                (observationalPosition >= 0 && (trialPosition < 0 || observationalPosition < trialPosition));
            const clinicalTrial = !observational && !/\btrial[ -]emulation\b/.test(design) && (
                trialPosition >= 0 ||
                (/\brandomi[sz]ed\b/.test(design) && !/\bnon[ -]?randomi[sz]ed\b/.test(design) &&
                    /\b(?:intervention|controlled|treatment)\b/.test(design))
            );
            if (/^clinical trials?$/.test(filter)) return clinicalTrial;
            if (filter !== 'prospective' && filter !== 'retrospective') return false;

            const temporal = filter === 'prospective' ? /\bprospective\b/ : /\bretrospective\b/;
            // Design is authoritative; Timing is only a legacy temporal fallback.
            if (/\b(?:prospective|retrospective)\b/.test(design)) return temporal.test(design);
            if (clinicalTrial) return false;
            return temporal.test(normalize(study.Timing));
        }

        currentStudies = allStudies.filter(study => {
            if (!matchesStudyDesign(study, timing)) return false;
            if (stage !== 'All' && study.Stage !== stage) return false;
            // Quality affects selection, not whether an extracted row is visible.
            if (measure !== 'All' && (study['Effect Type'] || '').toUpperCase() !== measure) return false;
            
            const studyExpType = exposureMeasurementGroup(study.exposure_measurement_type);
            if (exposureType === 'Dietary intake or supplement only') {
                if (studyExpType !== 'dietary_intake') return false;
            } else if (exposureType === 'Human biospecimen only') {
                if (studyExpType !== 'human_biospecimen') return false;
            } else if (exposureType === 'Unclear only' && studyExpType !== 'unclear') return false;
            return true;
        });

        sortCurrentStudies();
        renderStudiesTable();
    }

    function formatLifetimeIncidence(value) {
        if (value === null || value === undefined || value === '') return '';
        const numericValue = Number(value);
        return Number.isFinite(numericValue) ? numericValue.toFixed(3) : '';
    }

    function setDiseaseMenuOpen(isOpen) {
        if (!elements.diseaseMenu || !elements.diseaseTrigger) return;
        elements.diseaseMenu.classList.toggle('hidden', !isOpen);
        elements.diseaseTrigger.setAttribute('aria-expanded', String(isOpen));
    }

    function selectDiseaseScope(scope, optionButton, closeAfterSelect = true) {
        if (!scope || !elements.disease) return;
        const incidence = scope.incidence_percent === null || scope.incidence_percent === undefined || scope.incidence_percent === '' ? NaN : Number(scope.incidence_percent);
        elements.disease.value = scope.value;
        elements.disease.dataset.incidencePercent = Number.isFinite(incidence) ? String(incidence) : '';
        elements.disease.dataset.nonmalignant = String(scope.nonmalignant === true);
        elements.disease.dataset.scopeLabel = scope.label;
        elements.disease.dataset.scopeLevel = Array.isArray(scope.children) && scope.children.length > 0 ? 'category' : 'subtype';
        if (elements.diseaseTriggerLabel) {
            elements.diseaseTriggerLabel.removeAttribute('data-i18n');
            elements.diseaseTriggerLabel.textContent = uiText(scope.label);
        }

        if (elements.diseaseMenu) {
            elements.diseaseMenu.querySelectorAll('.disease-option').forEach(button => {
                const isSelected = button === optionButton;
                button.classList.toggle('is-selected', isSelected);
                button.setAttribute('aria-selected', String(isSelected));
            });
        }

        updateBaselineIncidence();
        elements.disease.dispatchEvent(new Event('change', { bubbles: true }));
        if (closeAfterSelect) setDiseaseMenuOpen(false);
    }

    function initializeDiseaseScopeSelector(payload) {
        if (!elements.diseaseMenu || !elements.diseaseTrigger || !elements.diseaseTree) return;
        const scopes = payload && Array.isArray(payload.scopes) ? payload.scopes : [];
        elements.diseaseMenu.replaceChildren();

        if (scopes.length === 0) {
            if (elements.diseaseTriggerLabel) {
                elements.diseaseTriggerLabel.textContent = uiText('No disease scopes available');
            }
            elements.diseaseTrigger.disabled = true;
            return;
        }

        const optionButtons = [];
        scopes.forEach((scope, siteIndex) => {
            const siteContainer = document.createElement('div');
            siteContainer.className = 'disease-site';

            const categoryButton = document.createElement('button');
            categoryButton.type = 'button';
            categoryButton.className = 'disease-option disease-category';
            categoryButton.setAttribute('role', 'treeitem');
            categoryButton.setAttribute('aria-selected', 'false');
            categoryButton.dataset.scopeValue = scope.value;

            const children = Array.isArray(scope.children) ? scope.children : [];
            const chevron = document.createElement('span');
            chevron.className = 'disease-category-chevron';
            chevron.setAttribute('aria-hidden', 'true');
            chevron.textContent = children.length > 0 ? '▶' : '';

            const categoryLabel = document.createElement('span');
            categoryLabel.className = 'disease-option-label';
            categoryLabel.textContent = uiText(scope.label);

            const categoryRate = document.createElement('span');
            categoryRate.className = 'disease-option-rate';
            categoryRate.textContent = ''; // The reference risk depends on Analysis Settings.

            categoryButton.append(chevron, categoryLabel, categoryRate);
            siteContainer.appendChild(categoryButton);
            optionButtons.push({ scope, button: categoryButton });

            if (children.length > 0) {
                const childrenId = `disease-children-${siteIndex}`;
                const childrenContainer = document.createElement('div');
                childrenContainer.id = childrenId;
                childrenContainer.className = 'disease-children hidden';
                childrenContainer.setAttribute('role', 'group');
                categoryButton.setAttribute('aria-expanded', 'false');
                categoryButton.setAttribute('aria-controls', childrenId);

                children.forEach(child => {
                    const childButton = document.createElement('button');
                    childButton.type = 'button';
                    childButton.className = 'disease-option disease-subtype';
                    childButton.setAttribute('role', 'treeitem');
                    childButton.setAttribute('aria-selected', 'false');
                    childButton.dataset.scopeValue = child.value;

                    const childLabel = document.createElement('span');
                    childLabel.className = 'disease-option-label';
                    childLabel.textContent = uiText(child.label);

                    const childRate = document.createElement('span');
                    childRate.className = 'disease-option-rate';
                    childRate.textContent = ''; // The reference risk depends on Analysis Settings.

                    childButton.append(childLabel, childRate);
                    childButton.addEventListener('click', event => {
                        event.stopPropagation();
                        selectDiseaseScope(child, childButton, true);
                    });
                    childrenContainer.appendChild(childButton);
                    optionButtons.push({ scope: child, button: childButton });
                });

                categoryButton.addEventListener('click', event => {
                    event.stopPropagation();
                    const shouldExpand = childrenContainer.classList.contains('hidden');
                    elements.diseaseMenu.querySelectorAll('.disease-category[aria-expanded]').forEach(button => {
                        button.setAttribute('aria-expanded', 'false');
                    });
                    elements.diseaseMenu.querySelectorAll('.disease-children').forEach(group => {
                        group.classList.add('hidden');
                    });
                    if (shouldExpand) {
                        categoryButton.setAttribute('aria-expanded', 'true');
                        childrenContainer.classList.remove('hidden');
                    }
                    selectDiseaseScope(scope, categoryButton, false);
                });
                siteContainer.appendChild(childrenContainer);
            } else {
                categoryButton.addEventListener('click', event => {
                    event.stopPropagation();
                    selectDiseaseScope(scope, categoryButton, true);
                });
            }

            elements.diseaseMenu.appendChild(siteContainer);
        });

        const initialValue = elements.disease.value;
        const initialOption = optionButtons.find(item => item.scope.value === initialValue) || optionButtons[0];
        selectDiseaseScope(initialOption.scope, initialOption.button, false);

        if (elements.diseaseTree.dataset.initialized !== 'true') {
            elements.diseaseTrigger.addEventListener('click', event => {
                event.stopPropagation();
                const isOpen = !elements.diseaseMenu.classList.contains('hidden');
                setDiseaseMenuOpen(!isOpen);
            });
            elements.diseaseTrigger.addEventListener('keydown', event => {
                if (event.key === 'ArrowDown') {
                    event.preventDefault();
                    setDiseaseMenuOpen(true);
                    elements.diseaseMenu.querySelector('.disease-category')?.focus();
                }
            });
            elements.diseaseMenu.addEventListener('keydown', event => {
                if (event.key === 'Escape') {
                    event.preventDefault();
                    setDiseaseMenuOpen(false);
                    elements.diseaseTrigger.focus();
                }
            });
            document.addEventListener('click', event => {
                if (!elements.diseaseTree.contains(event.target)) {
                    setDiseaseMenuOpen(false);
                }
            });
            elements.diseaseTree.dataset.initialized = 'true';
        }
    }

    function getBaselineRisk() {
        return window.AnalysisSettings.p0();
    }

    function updateBaselineIncidence() {
        window.AnalysisSettings.syncBaseline();
        updatePooledPowerAnalysis();
    }

    if (elements.disease) {
        elements.disease.addEventListener('change', updateBaselineIncidence);
        updateBaselineIncidence();
    }

    if (elements.analyzeBtn) {
        elements.analyzeBtn.addEventListener('click', () => runAnalysis());
    }

    let analysisSequence = 0;
    window.addEventListener('subexposuremodechange', () => {
        analysisSequence += 1;
        if (currentStudies.length || !elements.loading.classList.contains('hidden')) runAnalysis();
    });

    // Run Analysis Function
    async function runAnalysis() {
        await window.AnalysisSettings.ready;
        const disease = selectedDiseaseValue();
        const exposure = selectedExposureValue();
        const outcome = elements.outcome.value;
        const analysisLocale = uiLocale();

        if (!disease || !exposure) {
            alert(uiText('Please enter both disease and exposure.'));
            return;
        }

        const requestSequence = ++analysisSequence;
        const requestMode = window.includeSubexposures();

        elements.loading.classList.remove('hidden');
        if (elements.updateBtn) {
            elements.updateBtn.disabled = false;
            elements.updateBtn.textContent = uiText('Update Analysis');
        }
        elements.results.classList.add('hidden');
        elements.errorMsg.classList.add('hidden');

        try {
            const response = await fetch('/analyze', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                quality_filter: selectedQualityFilter(), allow_fair_quality: fairQualityRequested(),
                analysis_settings: window.AnalysisSettings.get(),
                min_cases: window.CaseCounts.minimum(elements.filterMinCases?.value), include_subexposures: requestMode,
                    disease,
                    exposure,
                    outcome,
                    exclude_meta: true,
                    use_downstream: useDownstream,
                    force_refresh: false,
                    locale: analysisLocale
                })
            });

            let data;
            try {
                data = await response.json();
            } catch (jsonErr) {
                // Ignore json parse error if not JSON
            }

            if (requestSequence !== analysisSequence || requestMode !== window.includeSubexposures()) return;

            if (!response.ok) {
                const errMsg = (data && data.error)
                    ? uiText(data.error)
                    : uiText('Server returned {status}: {text}', {
                        status: response.status,
                        text: response.statusText
                    });
                throw new Error(errMsg);
            }

            if (data && data.error) {
                elements.errorMsg.textContent = uiText(data.error);
                elements.errorMsg.classList.remove('hidden');
            } else {
                allStudies = data.studies;
                lastAnalysisContext = { disease, exposure };

                if (elements.studiesTbody) elements.studiesTbody.innerHTML = '';
                currentStudies = [...data.studies];
                sortCurrentStudies();
                updateResultsUI(data, { disease, exposure }, currentStudies.length, analysisLocale);
                // Reapply active filters when a sex change reloads all source rows.
                if ([elements.filterStage, elements.filterMeasure, elements.filterTiming]
                        .some(control => control && control.value !== 'All')
                        || (elements.filterExposureType && elements.filterExposureType.value !== 'Anything')
                        || fairQualityRequested()) {
                    applyFilters();
                } else {
                    renderStudiesTable();
                }
                elements.results.classList.remove('hidden');

                // Auto-trigger Update Analysis so only selected studies are included
                if (elements.updateBtn) {
                    setTimeout(() => {
                        if (requestSequence === analysisSequence && requestMode === window.includeSubexposures()) elements.updateBtn.click();
                    }, 500);
                }
            }
        } catch (e) {
            if (requestSequence !== analysisSequence || requestMode !== window.includeSubexposures()) return;
            elements.errorMsg.textContent = uiText(
                'Error: {message}. Please check your connection and server status.',
                { message: e.message }
            );
            elements.errorMsg.classList.remove('hidden');
            console.error("Analyze error:", e);
        } finally {
            if (requestSequence === analysisSequence) elements.loading.classList.add('hidden');
        }
    }

    // Update (Re-analyze) Logic
    if (elements.updateBtn) {
        elements.updateBtn.addEventListener('click', async () => {
            const requestSequence = ++analysisSequence;
            const checkboxes = document.querySelectorAll('.study-checkbox');
            const selectedStudies = [];

            checkboxes.forEach((cb) => {
                if (cb.checked && !cb.disabled) {
                    const idx = cb.getAttribute('data-index');
                    selectedStudies.push(currentStudies[idx]);
                }
            });

            if (selectedStudies.length === 0) {
                updateResultsUI({headline:null, studies:currentStudies, plot_url:null, funnel_plot_url:null, baujat_plot_url:null,
                    summary_html:'<p>No studies meet the selected pooling criteria.</p>'});
                return;
            }

            elements.updateBtn.textContent = uiText('Updating...');
            elements.updateBtn.disabled = true;
            const requestLocale = uiLocale();
            const requestMode = window.includeSubexposures();

            try {
                const res = await fetch('/reanalyze', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                quality_filter: selectedQualityFilter(), allow_fair_quality: fairQualityRequested(),
                analysis_settings: window.AnalysisSettings.get(),
                min_cases: window.CaseCounts.minimum(elements.filterMinCases?.value), include_subexposures: requestMode,
                        studies: selectedStudies,
                        disease: selectedDiseaseValue(),
                        exposure: selectedExposureValue(),
                        outcome: elements.outcome ? elements.outcome.value : 'Incidence',
                        exclude_meta: true,
                        locale: requestLocale
                    })
                });

                const data = await res.json();
                if (requestSequence !== analysisSequence || requestMode !== window.includeSubexposures()) return;
                if (data.error) alert(uiText(data.error));
                else if (!hasSelectedStudyRows()) {
                    pendingLocalePlotRefresh = false;
                    clearAnalysisPlots();
                } else if (requestLocale !== uiLocale()) {
                    // Do not flash a just-completed prior-language plot while
                    // the follow-up localized reanalysis is being scheduled.
                    pendingLocalePlotRefresh = true;
                } else {
                    updateResultsUI(
                        data,
                        { disease: selectedDiseaseValue(), exposure: selectedExposureValue() },
                        selectedStudies.length,
                        requestLocale
                    );
                }
            } catch (e) {
                if (requestSequence !== analysisSequence || requestMode !== window.includeSubexposures()) return;
                console.error("Update error:", e);
                alert(uiText('Failed to update analysis.'));
            } finally {
                if (requestSequence !== analysisSequence) return;
                elements.updateBtn.textContent = uiText('Update Analysis');
                elements.updateBtn.disabled = false;
                const shouldRefreshLocalePlots = pendingLocalePlotRefresh || requestLocale !== uiLocale();
                pendingLocalePlotRefresh = false;
                if (shouldRefreshLocalePlots && hasSelectedStudyRows()) {
                    window.setTimeout(() => elements.updateBtn.click(), 0);
                } else if (!hasSelectedStudyRows()) {
                    clearAnalysisPlots();
                }
            }
        });
    }

    function selectedCaseBaseline(study) {
        const baseline = {...window.AnalysisSettings.get(), ...window.AnalysisSettings.baseline()};
        return baseline;
    }

    function refreshCaseSelection(resetRanking = true) {
        if (resetRanking) resetCohortSelectionForFilters();
        window.CaseCounts.rememberSelection(currentStudies);
        renderStudiesTable();
        window.CaseCounts.restoreSelection(currentStudies);
    }

    window.updateStudyCounts = (index, field, value) => {
        currentStudies[index][field] = window.CaseCounts.count(value, field === 'Cases');
        if (field === 'Sample Size') currentStudies[index].Participants = currentStudies[index][field];
        refreshCaseSelection();
    };

    // Render Table
    function resetCohortSelectionForFilters() {
        // Removing an estimate can change the preferred contrast or latest
        // eligible publication. The server ranks the filtered candidates again.
        for (const row of allStudies) {
            if (row.sex_ineligible === true) continue;
            row.cohort_latest_excluded = false;
            delete row.cohort_selection_reason;
            row.estimate_selection_excluded = false;
            row.sex_combination = null;
            delete row.estimate_selection_reason;
            delete row['Settings Pooling Selected'];
        }
    }

    function renderStudiesTable(selectedStudySnapshot = null) {
        if (!elements.studiesTbody) return;
        elements.studiesTbody.innerHTML = '';

        currentStudies.forEach((study, index) => {
            const wasSelected = !(selectedStudySnapshot instanceof Set) || selectedStudySnapshot.has(study);
            const sourceStudy = study;
            study = qualitySelectionRow(study);
            const tr = document.createElement('tr');
            const outcomeTerm = uiText(elements.outcome && elements.outcome.value === 'Survival' ? 'Events' : 'Cases');

            if (study.verification_status === 'review_requested') tr.style.backgroundColor = '#fff8e1';


            const caseCounts = window.CaseCounts.refresh(study, selectedCaseBaseline(study));
            if (study !== sourceStudy) window.CaseCounts.refresh(sourceStudy, selectedCaseBaseline(sourceStudy));
            const casesVal = caseCounts.reported ?? NaN;
            const estCasesVal = caseCounts.estimated ?? NaN;
            const finalCasesVal = caseCounts.value ?? NaN;
            const passesMinimum = window.CaseCounts.meetsMinimum(caseCounts.value, elements.filterMinCases?.value);
            const status = String(study.final_classification || study.final_status || study.screening_status || '').trim().toLowerCase().replace(/[\s-]+/g, '_');
            const newDisease = elements.disease?.dataset.nonmalignant === 'true';
            const nonpoolable = newDisease && (status === 'eligible_not_poolable' || status === 'eligible_but_not_poolable');
            const nonmalignantPoolingBlock = newDisease && (study.pool === false || study.policy_poolable === false || study.scientific_pooling_eligible === false);
            const savedHold = study.subexposure_pooling_selected === false && study.subexposure_alternative !== true;
            const displayOnly = nonpoolable || nonmalignantPoolingBlock || savedHold || study.ui_display_only === true || (String(study['Quality Score'] || '').toLowerCase() === 'fair' && !study.fair_quality_opted_in);
            const excluded = study.cohort_latest_excluded === true || study.sex_ineligible === true
                || study.estimate_selection_excluded === true
                || (study['Settings Pooling Selected'] === false && !study.fair_quality_opted_in);
            const eligibleQuality = matchesQualitySelection(study);
            const isARR = false;
            const minCases = elements.filterMinCases ? (parseInt(elements.filterMinCases.value) || 0) : 0;
            const eligibleByDefault = !excluded && !displayOnly && eligibleQuality && passesMinimum;
            const isChecked = eligibleByDefault && wasSelected ? 'checked' : '';

            // Build Exclusion Reason Title
            let unselectedReason = "";
            if (!isChecked) {
                if (study.cohort_latest_excluded === true) unselectedReason = study.cohort_selection_reason;
                else if (study.estimate_selection_reason) unselectedReason = study.estimate_selection_reason;
                else if (displayOnly) {
                    unselectedReason = study.poolability_reason || study.display_only_reason || study.subexposure_pooling_reason || study.ui_display_reason
                        || (nonpoolable ? 'Eligible but not poolable' : (nonmalignantPoolingBlock ? 'Not pooled' : 'Eligible; JBI Fair — shown for review, not pooled'));
                    unselectedReason = uiText(unselectedReason);
                }
                else if (!eligibleQuality) unselectedReason = 'Not pooled: JBI rating is below Moderate';
                else if (minCases > 0 && isNaN(finalCasesVal)) unselectedReason = uiText('Excluded: Cases not specified or invalid');
                else if (minCases > 0 && finalCasesVal < minCases) {
                    const isEst = isNaN(casesVal);
                    unselectedReason = uiText('Excluded: Cases < {minimum}{estimated}', {
                        minimum: minCases,
                        estimated: isEst ? uiText(' (estimated)') : ''
                    });
                }
            }

            unselectedReason = escapeHtml(unselectedReason || '');
            // Build Quality Hover Details
            let qualityDetails = uiText(study['Quality Score'] || 'Not assessed');
            if (study.JBI && typeof study.JBI === 'object') {
                const answers = Object.entries(study.JBI)
                    .sort(([a], [b]) => {
                        const numA = parseInt(a.replace(/[^0-9]/g, '')) || 0;
                        const numB = parseInt(b.replace(/[^0-9]/g, '')) || 0;
                        return numA - numB;
                    })
                    .map(([q, ans]) => `${q.toUpperCase()}: ${uiText(String(ans))}`)
                    .join('\n');
                qualityDetails += `\n\n${uiText('JBI Assessment:')}\n${answers}`;
            }

            tr.title = ""; // Removed whole-row tooltip
            if (study.verification_status === 'review_requested') {
                tr.style.backgroundColor = '#fff8e1';
            } else if (!isChecked) {
                tr.style.opacity = '0.6'; // Make initially excluded rows look slightly faded
                tr.style.backgroundColor = 'rgba(200, 200, 200, 0.15)';
            }

            // A pending eligibility or model check is different from duplicate exposure rows.
            const review = study.provisional_review_id;
            const reported90 = study.combined_source_extraction?.reported_interval_90;
            const reviewSex = ['Male', 'Female'].includes(study.Gender) ? uiText(study.Gender) : '';
            const reviewNote = review
                ? [uiText('Provisional'), reviewSex, study.scientific_hold ? uiText('Not pooled') : ''].filter(Boolean).join(' · ')
                : '';
            tr.innerHTML = `
                <td style="text-align: center; padding: 0.75rem; vertical-align: middle;">
                    <button class="expand-btn" data-index="${index}" style="background: none; border: none; color: var(--primary); padding: 0; cursor: pointer; font-size: 1.1rem; width: 100%; display: flex; align-items: center; justify-content: center; transition: transform 0.2s;" onclick="window.toggleStudyDetails(${index}, this)">▶</button>
                </td>
                <td><input type="checkbox" class="study-checkbox" data-index="${index}" ${isChecked} ${eligibleByDefault ? '' : 'disabled'} title="${unselectedReason}"></td>
                <td>${index + 1}</td>
                <td title="${unselectedReason}">
                    ${reviewNote ? `<small style="display:block">${escapeHtml(reviewNote)}</small>` : nonmalignantPoolingBlock ? `<small style="display:block">${uiText('Not pooled')}</small>` : nonpoolable ? '<small style="display:block">Eligible but not poolable</small>' : (displayOnly ? (String(study['Quality Score'] || '').toLowerCase() === 'fair' ? '<small style="display:block">Eligible · JBI Fair · not pooled</small>' : '<small style="display:block">Overlapping estimate · not pooled</small>') : '')}
                    ${excluded && !displayOnly && unselectedReason ? `<small style="display:block">${unselectedReason}</small>` : ''}
                    ${study.subexposure_inherited ? `<small style="display:block">Subexposure: ${study.subexposure_source}</small>` : ''}
                    <a href="${study.Link}" target="_blank" class="notranslate" translate="no" style="color: var(--primary); text-decoration: none; font-weight: 800;">
                        ${(() => {
                            let parts = study.Study.split(' ');
                            let first = parts[0].toLowerCase();
                            if (first === 'van' || first === 'de' || first === 'la' || first === 'al') {
                                let nameParts = [];
                                for (let p of parts) {
                                    if (p === 'et' || p.startsWith('(')) break;
                                    nameParts.push(p);
                                }
                                if (nameParts.length > 1) nameParts.pop();
                                return nameParts.join(' ') + ' et al.';
                            }
                            return parts[0] + ' et al.';
                        })()}
                    </a>
                </td>
                <td>
                    <div style="display: flex; flex-direction: column; gap: 2px;">
                        <div style="display: flex; align-items: center; gap: 2px;">
                            <span class="notranslate" translate="no" style="font-size: 0.7em; min-width: 20px;">${study['Effect Type'] || 'NA'}</span>
                            <input type="number" step="0.001" value="${numericInputValue(study['Effect Size'])}" placeholder="NA"
                                   style="width: 60px; font-size: 0.8em;"
                                   onchange="currentStudies[${index}]['Effect Size'] = parseFloat(this.value)">
                        </div>
                        ${(() => {
                            const es = parseFloat(study['Effect Size']);
                            const type = window.AnalysisSettings.measure(study['Effect Type']);
                            if (!isNaN(es)) {
                                const p0 = getBaselineRisk();
                                if (p0 === null) return '';
                                const pctText = Number.isFinite(p0) ? (p0 * 100).toFixed(4) + '%' : 'unavailable; identity approximation';
                                if (type === 'OR' || type === 'ODDS RATIO') {
                                    const rr = window.AnalysisSettings.convert(es, 'OR', 'RR', p0);
                                    return `<div style="font-size: 0.65em; color: #777; padding-left: 2px;" title="${uiText('Estimated Relative Risk (assuming {risk} baseline risk)', { risk: pctText })}">${uiText('Est. RR:')} <span class="notranslate" translate="no">${rr.toFixed(3)}</span></div>`;
                                } else if (type === 'HR' || type === 'HAZARD RATIO') {
                                    const rr = window.AnalysisSettings.convert(es, type, 'RR', p0);
                                    return `<div style="font-size: 0.65em; color: #777; padding-left: 2px;" title="${uiText('Estimated Relative Risk (assuming {risk} baseline risk)', { risk: pctText })}">${uiText('Est. RR:')} <span class="notranslate" translate="no">${rr.toFixed(3)}</span></div>`;
                                }
                            }
                            return '';
                        })()}
                    </div>
                </td>
                <td>
                    ${review && Array.isArray(reported90) && reported90.length === 2 && reported90.every(Number.isFinite)
                        ? `<small style="display:block">${uiText('90% CI')} ${reported90.join('–')}</small>` : ''}
                    <div style="display: flex; gap: 2px;">
                        <input type="number" step="0.001" value="${numericInputValue(study['Lower CI'])}" placeholder="NA" style="width: 50px; font-size: 0.8em;" onchange="currentStudies[${index}]['Lower CI'] = parseFloat(this.value)">
                        <input type="number" step="0.001" value="${numericInputValue(study['Upper CI'])}" placeholder="NA" style="width: 50px; font-size: 0.8em;" onchange="currentStudies[${index}]['Upper CI'] = parseFloat(this.value)">
                    </div>
                </td>
                <td>
                    <div style="display:flex; flex-direction:column; gap:3px;">
                        <div style="display:flex; align-items:center; gap:3px; font-size:0.75em;">
                            <span style="opacity:0.65;">N:</span>
                            <input type="number" step="1" value="${parseInt(String(study.Participants || study['Sample Size'] || '').replace(/,/g,'')||0) || ''}"
                                   style="width:68px; font-size:0.95em;"
                                   onchange="window.updateStudyCounts(${index}, 'Sample Size', this.value)">
                        </div>
                        <div style="display:flex; align-items:center; gap:3px; font-size:0.75em;">
                            <span style="opacity:0.65;">${outcomeTerm}:</span>
                            <input type="number" step="1" 
                                   value="${caseCounts.reported ?? ''}"
                                   placeholder="${study['Estimated Cases'] !== undefined && study['Estimated Cases'] !== null ? uiText('est. {count}', { count: study['Estimated Cases'] }) : ''}"
                                   style="width:68px; font-size:0.95em;"
                                   onchange="window.updateStudyCounts(${index}, 'Cases', this.value)">
                        </div>
                    </div>
                </td>
                <td>
                    <div class="quality-badge quality-${(study['Quality Score'] || 'unknown').toLowerCase()}"
                         title="${qualityDetails}"
                         style="font-size: 0.7rem; padding: 2px 6px; border-radius: 12px; color: white; cursor: help;${study['Quality Score'] ? '' : 'background-color:#536275;'}">
                         ${uiText(study['Quality Score'] || 'Not assessed')}
                    </div>
                </td>
                <td>
                    <button onclick="window.verifyStudy('${study.PMID}', this)" style="cursor: pointer;">✓ ${study.verifications || 0}</button>
                </td>
                <td>
                    <button onclick="window.excludeStudy('${study.PMID}', this)" 
                            style="cursor: pointer; background: ${(study.exclusion_flags || 0) > 0 ? '#f57c00' : '#6c757d'}; color: white; border: none; padding: 2px 8px; border-radius: 4px;"
                            title="${uiText('Flag for developer review (2 flags email developers; results do not change)')}">
                        ⚑ ${study.exclusion_flags || 0}
                    </button>
                </td>
                <td class="notranslate" translate="no" style="font-size: 0.75em;" title="${unselectedReason}">${study.Reference || '-'}</td>
                <td style="font-size: 0.75em;" title="${unselectedReason}">
                    <b>${uiText('Context:')}</b> ${localizedStudyValue(study.comparison_type, 'comparison_type')}<br>
                    ${(study.direction_imputed || study.effect_direction_imputed || study.comparison_direction_imputed || study.comparison_type_imputed || study.reference_category_imputed) ? '<span title="Default higher/yes versus lower/no direction assumed under the review protocol" style="font-size:.75em;color:#805300">Direction imputed</span><br>' : ''}
                    ${study.effect_size_imputed ? '<span style="font-size:.75em">Estimate imputed from CI</span><br>' : ''}
                    ${study.ci_verification_failed ? '<span>Unverified p-derived interval excluded</span><br>' :
                        (study.ci_imputed && study.ci_source_p_value != null ? `<span>95% CI derived from two-sided Wald p = ${Number(study.ci_source_p_value)}</span><br>` : '')}
                    ${study.sex_combination ? `<span>50/50 population RR ${Number(study.sex_combination.combined_rr).toFixed(3)}
                        (${study.sex_combination.baseline_source === 'article' ? 'article risks' : study.sex_combination.baseline_source === 'seer' ? 'SEER risks' : 'arithmetic mean'})</span><br>` : ''}
                    <b>${uiText('Design:')}</b> ${localizedStudyValue(study.Design, 'design')}<br>
                    <b>${uiText('Timing:')}</b> ${localizedStudyValue(study.Timing, 'timing')}<br>
                    <b>${uiText('Location:')}</b> ${localizedStudyValue(study.Continent, 'continent')}<br>
                    <b>${uiText('Ethnicity:')}</b> ${localizedStudyValue(study.Ethnicity || study.ethnicity || 'Not reported', 'ethnicity')}<br>
                    <b>${uiText('Exposure quantification:')}</b><br>
                    <select ${study.exposure_measurement_overridden ? 'disabled title="Intake inferred from the exposure list because the report does not specify the method."' : ''} onchange="
                        if (!('exposure_measurement_type_original' in currentStudies[${index}])) {
                            currentStudies[${index}].exposure_measurement_type_original = currentStudies[${index}].exposure_measurement_type;
                        }
                        currentStudies[${index}].exposure_measurement_type = this.value;
                        (function(selectEl) {
                        const val = selectEl.value;
                        if (val === 'dietary_intake') selectEl.style.color = '#2e7d32';
                        else if (val === 'human_biospecimen') selectEl.style.color = 'var(--primary)';
                        else selectEl.style.color = '#e65100';
                    })(this)" style="font-weight: bold; border: 1px solid #ccc; border-radius: 4px; padding: 2px; font-size: 0.8em; max-width: 100%; box-sizing: border-box; color: ${
                        (() => {
                            const t = study.exposure_measurement_type || 'unclear';
                            if (t === 'dietary_intake') return '#2e7d32';
                            if (t === 'human_biospecimen') return 'var(--primary)';
                            return '#e65100';
                        })()
                    }">
                        <option value="unclear" ${(!study.exposure_measurement_type || study.exposure_measurement_type === 'unclear') ? 'selected' : ''}>${uiText('Unclear')}</option>
                        <option value="dietary_intake" ${study.exposure_measurement_type === 'dietary_intake' ? 'selected' : ''}>${uiText('Dietary intake or supplement only')}</option>
                        <option value="human_biospecimen" ${study.exposure_measurement_type === 'human_biospecimen' ? 'selected' : ''}>${uiText('Biospecimen')}</option>
                    </select>
                    ${study.exposure_measurement_overridden ? `<br><small>${uiText('Inferred from exposure name')}</small>` : ''}
                </td>
                <td class="notranslate" translate="no" style="font-size: 0.75em;" title="${unselectedReason}">${study.Journal || '-'}</td>
                <td class="notranslate" translate="no" style="font-size: 0.75em;" title="${unselectedReason}">${study.Year || '-'}</td>
            `;

            // Build Details row
            const detailsTr = document.createElement('tr');
            detailsTr.className = 'details-row hidden';
            detailsTr.id = `details-row-${index}`;
            if (study.verification_status === 'review_requested') detailsTr.style.backgroundColor = '#fff8e1';
            else if (!isChecked) detailsTr.style.backgroundColor = 'rgba(200, 200, 200, 0.15)';
            else detailsTr.style.backgroundColor = '#fafafa';

            // Get supporting text dictionary safely
            const est = study.extraction_supporting_text || {
                "sample_size": "",
                "effect_size": "",
                "effect_direction": "",
                "p_value": "",
                "confidence_interval": "",
                "outcome_definition": "",
                "exposure_definition": ""
            };
            const snippetValue = (value) => value
                ? `<span class="notranslate" translate="no">"${value}"</span>`
                : `<i>${uiText('Not available')}</i>`;

            detailsTr.innerHTML = `
                <td colspan="14" style="padding: 1.25rem 2rem; border-bottom: 1px solid var(--border);">
                    <div class="snippets-container" style="display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 1.25rem; border-left: 4px solid var(--primary); padding-left: 1.25rem; margin-left: 0.5rem;">
                        <div class="snippet-item" style="display: flex; flex-direction: column; gap: 0.25rem;">
                            <span style="font-weight: 700; color: #555; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em;">${uiText('Exposure Measurement Explanation')}</span>
                            ${study.exposure_measurement_type_original ? `<small>${uiText('Source measurement')} · <span translate="no">${escapeHtml(study.exposure_measurement_type_original)}</span></small>` : ''}
                            <span style="font-size: 0.88rem; font-style: italic; color: #111; line-height: 1.45;">${snippetValue(study.exposure_measurement_supporting_text)}</span>
                        </div>
                        <div class="snippet-item" style="display: flex; flex-direction: column; gap: 0.25rem;">
                            <span style="font-weight: 700; color: #555; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em;">${uiText('Sample Size Quote')}</span>
                            <span style="font-size: 0.88rem; font-style: italic; color: #111; line-height: 1.45;">${snippetValue(est.sample_size)}</span>
                        </div>
                        <div class="snippet-item" style="display: flex; flex-direction: column; gap: 0.25rem;">
                            <span style="font-weight: 700; color: #555; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em;">${uiText('Effect Size Quote')}</span>
                            <span style="font-size: 0.88rem; font-style: italic; color: #111; line-height: 1.45;">${snippetValue(est.effect_size)}</span>
                        </div>
                        <div class="snippet-item" style="display: flex; flex-direction: column; gap: 0.25rem;">
                            <span style="font-weight: 700; color: #555; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em;">${uiText('Effect Direction Quote')}</span>
                            <span style="font-size: 0.88rem; font-style: italic; color: #111; line-height: 1.45;">${snippetValue(est.effect_direction)}</span>
                        </div>
                        <div class="snippet-item" style="display: flex; flex-direction: column; gap: 0.25rem;">
                            <span style="font-weight: 700; color: #555; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em;">${uiText('P-Value Quote')}</span>
                            <span style="font-size: 0.88rem; font-style: italic; color: #111; line-height: 1.45;">${snippetValue(est.p_value)}</span>
                        </div>
                        <div class="snippet-item" style="display: flex; flex-direction: column; gap: 0.25rem;">
                            <span style="font-weight: 700; color: #555; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em;">${uiText('Confidence Interval Quote')}</span>
                            <span style="font-size: 0.88rem; font-style: italic; color: #111; line-height: 1.45;">${snippetValue(est.confidence_interval)}</span>
                        </div>
                        <div class="snippet-item" style="display: flex; flex-direction: column; gap: 0.25rem;">
                            <span style="font-weight: 700; color: #555; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em;">${uiText('Outcome Definition Quote')}</span>
                            <span style="font-size: 0.88rem; font-style: italic; color: #111; line-height: 1.45;">${snippetValue(est.outcome_definition)}</span>
                        </div>
                        <div class="snippet-item" style="display: flex; flex-direction: column; gap: 0.25rem;">
                            <span style="font-weight: 700; color: #555; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em;">${uiText('Exposure Definition Quote')}</span>
                            <span style="font-size: 0.88rem; font-style: italic; color: #111; line-height: 1.45;">${snippetValue(est.exposure_definition)}</span>
                        </div>
                    </div>
                </td>
            `;

            if(study.preprint_derived===true){tr.classList.add('preprint-derived');const article=tr.querySelector('a[href]');if(article){article.append(document.createTextNode(' · Preprint'));article.title='Preprint-derived statistics; this source has not been peer reviewed.';}}
            const cohortDetails = document.createElement('div');
            cohortDetails.className = 'snippet-item cohort-details';
            const cohortHeading = document.createElement('strong');
            cohortHeading.textContent = 'Cohort / study name';
            const cohortValue = document.createElement('div');
            cohortValue.className = 'notranslate';
            cohortValue.setAttribute('translate', 'no');
            cohortValue.textContent = study['Cohort Name'] || 'Not reported';
            const cohortDate = document.createElement('div');
            cohortDate.textContent = 'Publication date: ' + (study['Cohort Publication Date'] || 'Not reported');
            const cohortSource = document.createElement('div');
            cohortSource.textContent = 'Name source: ' + ({published_abstract:'Published abstract',saved_row:'Saved study record',registry_exact_record:'Saved cohort registry for this estimate',registry_publication:'Saved cohort registry for this publication',registry_exact_record_unresolved:'Unresolved for this estimate',unresolved:'Not reported'}[study.cohort_provenance?.identity_source] || 'Not reported');
            cohortDetails.append(cohortHeading, cohortValue, cohortDate, cohortSource);
            if (study.preprint_derived === true) {
                const sourceNotice=document.createElement('div');sourceNotice.className='preprint-evidence-details preprint-derived';
                const sourceTitle=document.createElement('strong');sourceTitle.className='preprint-evidence-badge';sourceTitle.textContent='Preprint-derived evidence — not peer reviewed';
                const sourceInfo=document.createElement('div');
                sourceInfo.textContent=`${study.preprint_source?.id || ''} · version ${study.preprint_source?.version || 'not recorded'} · posted ${study.preprint_source?.posted_date || 'not recorded'}. Journal PMID and publication date remain the article anchor.`;
                sourceNotice.append(sourceTitle,sourceInfo);
                if(study.preprint_source?.url){const link=document.createElement('a');link.href=study.preprint_source.url;link.target='_blank';link.rel='noopener';link.textContent='Preprint source used for these statistics';sourceNotice.append(link);}
                cohortDetails.prepend(sourceNotice);
            }

            if (study.cohort_latest_excluded === true) {
                const cohortReason = document.createElement('div');
                cohortReason.textContent = study.cohort_selection_reason;
                cohortDetails.appendChild(cohortReason);
            }
            (detailsTr.querySelector('.snippets-container') || detailsTr.querySelector('td'))?.prepend(cohortDetails);

            elements.studiesTbody.appendChild(tr);
            elements.studiesTbody.appendChild(detailsTr);
        });
        updateSortIcons();
    }

    // Toggle details row visibility
    window.toggleStudyDetails = (index, btn) => {
        const detailsRow = document.getElementById(`details-row-${index}`);
        if (!detailsRow) return;
        
        if (detailsRow.classList.contains('hidden')) {
            detailsRow.classList.remove('hidden');
            btn.textContent = '▼';
            btn.style.color = 'var(--primary-hover)';
        } else {
            detailsRow.classList.add('hidden');
            btn.textContent = '▶';
            btn.style.color = 'var(--primary)';
        }
    };

    // Verify Study (attached to window for inline onclick)
    window.verifyStudy = async (pmid, btn) => {
        if (!pmid) return;
        const study = currentStudies.find(s => String(s.PMID) === String(pmid));
        const disease = selectedDiseaseValue();
        const exposure = selectedExposureValue();
        const outcome = elements.outcome.value;
        
        try {
            const res = await fetch('/verify', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ include_subexposures: window.includeSubexposures(), pmid, study_data: study, disease, exposure, outcome })
            });
            if (res.ok) {
                const data = await res.json();
                btn.textContent = `✓ ${data.count}`;
                if (study) study.verifications = data.count;
                if (data.review_requested) {
                    if (study) study.verification_status = 'review_requested';
                    btn.style.background = '#f57c00';
                    if (data.notification_sent) {
                        alert(uiText('Two matching submissions were received. Developers have been emailed for review; results remain unchanged.'));
                    } else if (!data.notification_already_sent) {
                        alert(uiText('Developer review was requested, but the notification email could not be sent. Results remain unchanged.'));
                    }
                }
            }
        } catch (e) {
            console.error("Verify error:", e);
        }
    };

    window.excludeStudy = async (pmid, btn) => {
        if (!pmid) return;
        if (!confirm(uiText('Flag this study for developer review? Two flags will email developers but will not change the results.'))) return;

        try {
            const disease = selectedDiseaseValue();
            const exposure = selectedExposureValue();
            const outcome = elements.outcome.value;

            const res = await fetch('/exclude', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ include_subexposures: window.includeSubexposures(), pmid, study_data: currentStudies.find(s => String(s.PMID) === String(pmid)), disease, exposure, outcome })
            });
            if (res.ok) {
                const data = await res.json();
                const study = currentStudies.find(s => String(s.PMID) === String(pmid));
                if (study) study.exclusion_flags = data.exclusions;
                btn.textContent = `⚑ ${data.exclusions}`;
                btn.style.background = '#f57c00';
                if (data.review_requested) {
                    if (study) study.verification_status = 'review_requested';
                    if (data.notification_sent) {
                        alert(uiText('The review threshold was reached. Developers have been emailed; results remain unchanged.'));
                    } else if (data.notification_already_sent) {
                        alert(uiText('Developers were already notified about these flags. Results remain unchanged.'));
                    } else {
                        alert(uiText('Developer review was requested, but the notification email could not be sent. Results remain unchanged.'));
                    }
                }
            }
        } catch (e) {
            console.error("Exclude error:", e);
        }
    };

    // Sorting
    function sortCurrentStudies() {
        const field = currentSort.field;
        const qualityOrder = { Good: 0, Moderate: 1, Fair: 2, Poor: 3 };

        currentStudies.sort((a, b) => {
            let valA = a[field], valB = b[field];
            if (field === 'Effect Size') { valA = parseFloat(a[field]); valB = parseFloat(b[field]); }
            if (field === 'Sample Size') {
                valA = parseInt(String(a.Participants || a['Sample Size'] || '').replace(/,/g, ''), 10);
                valB = parseInt(String(b.Participants || b['Sample Size'] || '').replace(/,/g, ''), 10);
                if (Number.isNaN(valA)) valA = currentSort.direction === 'asc' ? Infinity : -Infinity;
                if (Number.isNaN(valB)) valB = currentSort.direction === 'asc' ? Infinity : -Infinity;
            }
            if (field === 'Quality Score') {
                valA = qualityOrder[a[field]] ?? qualityOrder.Fair;
                valB = qualityOrder[b[field]] ?? qualityOrder.Fair;
            }
            if (valA < valB) return currentSort.direction === 'asc' ? -1 : 1;
            if (valA > valB) return currentSort.direction === 'asc' ? 1 : -1;
            return 0;
        });
    }

    window.handleSort = (field) => {
        if (currentSort.field === field) currentSort.direction = currentSort.direction === 'asc' ? 'desc' : 'asc';
        else { currentSort.field = field; currentSort.direction = 'asc'; }

        sortCurrentStudies();
        renderStudiesTable();
    };

    function updateSortIcons() {
        document.querySelectorAll('th.sortable').forEach(th => th.classList.remove('sort-asc', 'sort-desc'));
        const map = { 'Study': 'th-study', 'Effect Size': 'th-es', 'Sample Size': 'th-n-cases', 'Quality Score': 'th-quality', 'Year': 'th-year', 'Journal': 'th-journal' };
        const id = map[currentSort.field];
        if (id) {
            const el = document.getElementById(id);
            if (el) el.classList.add(currentSort.direction === 'asc' ? 'sort-asc' : 'sort-desc');
        }
    }

    function updateLastUpdated(ts = null) {
        if (!elements.lastUpdated || ts === null || ts === undefined || ts === '') return;
        if (ts !== null && ts !== undefined) lastUpdatedValue = ts;
        const date = typeof ts === 'number' || /^\d+(?:\.\d+)?$/.test(String(ts))
            ? new Date(Number(ts) * 1000)
            : new Date(String(ts).replace(' ', 'T'));
        if (!Number.isFinite(date.getTime())) return;
        elements.lastUpdated.dateTime = date.toISOString();
        elements.lastUpdated.dataset.savedTimestamp = String(ts);
        elements.lastUpdated.textContent = date.toLocaleString(window.MetaGutI18n?.getLanguage() || 'en');
    }
    function mergeCohortSelectionUpdates(data) {
        if (!Array.isArray(data.studies)) return;
        // A PMID can identify multiple sex strata and contrasts. Match only
        // immutable source rows, even when the reported ratio has been edited.
        const selection = new Map(data.studies.filter(row => row['Cache Row ID'])
            .map(row => [row['Cache Row ID'], row]));
        if (!selection.size) return;
        for (const row of allStudies) {
            const update = selection.get(row['Cache Row ID']);
            if (!update) continue;
            for (const field of ['Cohort Name', 'Cohort Publication Date', 'cohort_provenance', 'cohort_ids',
                'cohort_selection_record_id', 'cohort_record_metadata_id', 'cohort_record_metadata',
                'cohort_record_metadata_source', 'cohort_latest_excluded', 'cohort_selection_reason',
                'cohort_selection_evaluated', 'estimate_selection_excluded', 'estimate_selection_reason',
                'sex_ineligible', 'subexposure_alternative', 'subexposure_pooling_selected',
                'sex_combination', 'ci_verification_failed', 'ci_imputed', 'ci_source_p_value',
                'Settings Pooling Selected']) {
                if (field in update) row[field] = update[field];
            }
        }
        window.CaseCounts.rememberSelection(currentStudies);
        renderStudiesTable();
        window.CaseCounts.restoreSelection(currentStudies);
    }

    function updateResultsUI(data, analysisContext = null, studyCount = null, plotLocale = null) {
        data = window.AnalysisSettings.receive(data);
        mergeCohortSelectionUpdates(data);

        // A Fair-only scope must clear the previous scope's pooled result.
        lastHeadlineData = null;
        lastHeadlineStudyCount = null;
        clearAnalysisPlots();
        if (elements.headlineResult) elements.headlineResult.classList.add('hidden');
        if (elements.heterogeneityStats) elements.heterogeneityStats.classList.add('hidden');
        if (elements.resultsInterpretation) {
            elements.resultsInterpretation.textContent = '';
            elements.resultsInterpretation.style.display = 'none';
        }
        if (elements.forestPlot) {
            if (data.plot_url) {
                elements.forestPlot.src = cacheBustedAssetUrl(data.plot_url);
                elements.forestPlot.style.display = '';
            } else {
                elements.forestPlot.removeAttribute('src');
                elements.forestPlot.style.display = 'none';
            }
        }
        if (elements.funnelPlot) {
            if (data.funnel_plot_url) {
                elements.funnelPlot.src = cacheBustedAssetUrl(data.funnel_plot_url);
                elements.funnelPlot.style.display = '';
            } else {
                elements.funnelPlot.removeAttribute('src');
                elements.funnelPlot.style.display = 'none';
            }
        }
        lastPlotLocale = data.plot_locale || plotLocale || lastPlotLocale;

        if (data.headline && elements.headlineResult) {
            if (analysisContext) lastAnalysisContext = { ...analysisContext };
            lastHeadlineStudyCount = data.pooled_study_count || studyCount
                || data.headline.study_count
                || data.headline.k
                || currentStudies.length;
            elements.headlineResult.classList.remove('hidden');
            elements.pooledEs.textContent = data.headline.pooled_es;
            elements.pooledCi.textContent = `${data.headline.ci_low}, ${data.headline.ci_upp}`;
            elements.interpretation.textContent = data.headline.interpretation;

            // Estimated RR
            // Since the pooled result is now explicitly calculated as an RR in the backend,
            // we no longer need to show the estimated OR/HR conversions for the headline.
            const rrContainer = document.getElementById('estimated-rr-container');
            if (rrContainer) {
                rrContainer.style.display = 'none';
            }

            // Save original data for measure transformation toggle
            lastHeadlineData = JSON.parse(JSON.stringify(data.headline));
            if (elements.displayMeasure) {
                // Reset to RR whenever new data is loaded
                elements.displayMeasure.value = window.AnalysisSettings.get().effect_measure;
            }
            applyResultMeasureTransformation();

            // Heterogeneity & Egger's
            if (elements.heterogeneityStats) {
                elements.heterogeneityStats.classList.remove('hidden');
                elements.valI2.textContent = data.headline.i2 !== null ? data.headline.i2 : '-';
                elements.valTau2.textContent = data.headline.tau2 !== null ? data.headline.tau2 : '-';
                elements.valEggers.textContent = (data.headline.eggers_p !== null && data.headline.eggers_p !== undefined) ? data.headline.eggers_p.toFixed(4) : '-';
            }

            // Pooled Power Analysis Update
            updatePooledPowerAnalysis();
            if (elements.pooledIncidence && !elements.pooledIncidence.hasListener) {
                elements.pooledIncidence.addEventListener('input', updatePooledPowerAnalysis);
                elements.pooledIncidence.hasListener = true;
            }
            if (elements.powerAlpha && !elements.powerAlpha.hasListener) {
                elements.powerAlpha.addEventListener('input', updatePooledPowerAnalysis);
                elements.powerAlpha.hasListener = true;
            }
            if (elements.powerValue && !elements.powerValue.hasListener) {
                elements.powerValue.addEventListener('input', updatePooledPowerAnalysis);
                elements.powerValue.hasListener = true;
            }
            if (elements.powerSides && !elements.powerSides.hasListener) {
                elements.powerSides.addEventListener('change', updatePooledPowerAnalysis);
                elements.powerSides.hasListener = true;
            }
            if (elements.powerEffect && !elements.powerEffect.hasListener) {
                elements.powerEffect.addEventListener('change', updatePooledPowerAnalysis);
                elements.powerEffect.hasListener = true;
            }
            if (elements.powerArms && !elements.powerArms.hasListener) {
                elements.powerArms.addEventListener('change', updatePooledPowerAnalysis);
                elements.powerArms.hasListener = true;
            }

            // Influence & Sensitivity
            if (elements.influenceSection) {
                if (data.baujat_plot_url || (data.headline.loo_results && data.headline.loo_results.length > 0)) {
                    elements.influenceSection.classList.remove('hidden');
                    if (elements.baujatPlot && data.baujat_plot_url) {
                        elements.baujatPlot.src = cacheBustedAssetUrl(data.baujat_plot_url);
                        elements.baujatPlot.style.display = '';
                    } else if (elements.baujatPlot) {
                        elements.baujatPlot.removeAttribute('src');
                        elements.baujatPlot.style.display = 'none';
                    }
                    if (elements.looTbody && data.headline.loo_results) {
                        elements.looTbody.innerHTML = '';
                        data.headline.loo_results.forEach(res => {
                            const tr = document.createElement('tr');
                            tr.innerHTML = `
                                <td class="notranslate" translate="no">${res.omitted}</td>
                                <td data-loo-significant="${Boolean(res.is_significant)}" style="color: ${res.is_significant ? 'var(--primary)' : '#666'}">
                                    ${(res.pooled_es !== undefined && res.pooled_es !== null) ? res.pooled_es.toFixed(2) : '-'} (${(res.ci_low !== undefined && res.ci_low !== null) ? res.ci_low.toFixed(2) : '-'}, ${(res.ci_upp !== undefined && res.ci_upp !== null) ? res.ci_upp.toFixed(2) : '-'})
                                </td>
                            `;
                            elements.looTbody.appendChild(tr);
                        });
                    }
                } else {
                    elements.influenceSection.classList.add('hidden');
                }
            }
        }



        // Update Table Head
        const thCases = document.getElementById('th-n-cases');
        if (thCases && elements.outcome) {
            const term = uiText(elements.outcome.value === 'Survival' ? 'Events' : 'Cases');
            thCases.innerHTML = `N<span class="sort-icon"></span> / ${term}`;
        }
    }

    // Measure Transformation Logic
    if (elements.displayMeasure) {
        elements.displayMeasure.addEventListener('change', applyResultMeasureTransformation);
    }

    function applyResultMeasureTransformation() {
        if (!lastHeadlineData || !elements.pooledEs || !elements.pooledCi) return;
        const measure = window.AnalysisSettings.get().effect_measure;
        const convert = value => window.AnalysisSettings.convert(value, 'RR', measure);
        const es = convert(lastHeadlineData.pooled_es), low = convert(lastHeadlineData.ci_low), upp = convert(lastHeadlineData.ci_upp);
        const pi_low = convert(lastHeadlineData.pi_low), pi_upp = convert(lastHeadlineData.pi_upp);
        const fmt = value => Number.isFinite(value) ? value.toFixed(2) : 'N/A';
        const label = {RR:'Pooled Relative Risk (RR)',HR:'Pooled Hazard Ratio (HR)',OR:'Pooled Odds Ratio (OR)'}[measure];
        if (elements.pooledLabel) elements.pooledLabel.textContent = uiText(label);
        elements.pooledEs.textContent = fmt(es);
        elements.pooledCi.textContent = `${fmt(low)}, ${fmt(upp)}`;
        if (elements.piContainer && elements.pooledPi) {
            elements.pooledPi.textContent = `${fmt(pi_low)}, ${fmt(pi_upp)}`;
            elements.piContainer.style.display = Number.isFinite(pi_low) && Number.isFinite(pi_upp) ? 'inline' : 'none';
        }
        if (typeof renderHeadlineInterpretation === 'function') renderHeadlineInterpretation(measure,es,low,upp);
        else if (elements.interpretation) elements.interpretation.textContent = `${measure}: ${fmt(es)} (95% CI ${fmt(low)}–${fmt(upp)}).`;
        if (typeof renderResultsInterpretation === 'function') renderResultsInterpretation(measure,es,low,upp);
        else if (elements.resultsInterpretation) elements.resultsInterpretation.textContent = `Pooled ${measure} ${fmt(es)} (95% CI ${fmt(low)}–${fmt(upp)}), using the reference risk and conversion assumptions in Settings.`;
        if (typeof renderFunnelInterpretation === 'function') renderFunnelInterpretation();
        updatePooledPowerAnalysis();
    }

    function updatePooledPowerAnalysis() {
        window.AnalysisSettings.power(elements, lastHeadlineData);
    }

    // --- Tab Switching Logic (Removed as only one tab remains) ---

    // --- Power Calculator Logic (Helper for integrated results calculator) ---
    function getZ(p) {
        if (p < 0.5) return -getZ(1 - p);
        const t = Math.sqrt(-2.0 * Math.log(1.0 - p));
        const c0 = 2.515517, c1 = 0.802853, c2 = 0.010328;
        const d1 = 1.432788, d2 = 0.189269, d3 = 0.001308;
        return t - (c0 + c1 * t + c2 * t * t) / (1.0 + d1 * t + d2 * t * t + d3 * t * t * t);
    }
});
