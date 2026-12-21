"""Apply context-level findings that scalar reconciliation alone cannot encode.

Keys include disease and exposure because other targets in the same report can
have different decisions. Numbers refer to the final December Astra questions.
"""
from scripts import poolability_policy as policy

# Omission extends to the entire context only where the endpoint or exposure
# disqualifies the full series, including the primary.
_WRONG = {
    '15838831|Alcohol|Colorectal cancer': (16464, 'EXPOSURE-MISMATCH', 'Beer entitlement by occupation was a proxy. Individual consumption was unrecorded.'),
    '1639537|Alcohol|Liver and intrahepatic bile duct cancer': (1113, 'EXPOSURE-MISMATCH', 'Hospital diagnoses of alcoholism defined the study groups without measured alcohol intake.'),
    '28965221|Alcohol|Liver and intrahepatic bile duct cancer': (28265, 'EXPOSURE-MISMATCH', 'Both sex-specific hazard ratios concern ICD-coded alcohol use disorder history.'),
    '33998355|Eggs|Colorectal cancer': (31069, 'CANCER-MISMATCH', 'The 64-case series included two duodenal papilla tumors with no colorectal-only egg estimate.'),
    '33998355|Processed meat intake|Colorectal cancer': (31075, 'CANCER-MISMATCH', 'Both processed meat analyses included two duodenal papilla tumors in the colorectal case series.'),
    '12827412|Alcohol|Colorectal cancer': (14417, 'WRONG-OUTCOME', 'All participants already had colorectal cancer. The comparison concerned synchronous versus single tumors.'),
    '12875624|Low-sodium diet|Esophagus cancer': (14458, 'EXPOSURE-MISMATCH', 'Only taste preference was assessed. Dietary sodium intake and low-sodium diet adherence were unmeasured.'),
    '1612778|Total dietary fiber intake|Gallbladder adenocarcinoma': (1048, 'CANCER-MISMATCH', 'No adenocarcinoma-specific cases or estimates were separated from combined gallbladder cancer.'),
    '2515177|Eggs|Gallbladder adenocarcinoma': (2693, 'CANCER-MISMATCH', 'The egg estimate covers gallbladder cancer without a separate adenocarcinoma analysis.'),
    '20427463|Calorie-restricted diet|Colorectal cancer': (21945, 'EXPOSURE-MISMATCH', 'Hunger Winter residence was a geographic famine proxy without individual dietary intake measurements.'),
    '24972776|Calorie-restricted diet|Colorectal cancer': (26002, 'EXPOSURE-MISMATCH', 'Hunger Winter residence was a geographic famine proxy without individual dietary intake measurements.'),
    '23193003|Iron|Esophagus cancer': (24187, 'EXPOSURE-MISMATCH', 'Both esophageal comparisons concern heme iron rather than overall iron intake.'),
    '24175780|Tea|Esophagus cancer': (25138, 'EXPOSURE-MISMATCH', 'The study compared tea temperatures alone without any tea use, amount or frequency contrast.'),
    '28692587|Iron|Colorectal cancer': (27978, 'DIAGNOSTIC-MECHANISTIC', 'The analysis assessed anemia markers as predictors of colorectal cancer detection and timing.'),
    '8481495|Alcohol|Small intestine cancer': (7132, 'WRONG-OUTCOME', 'Cases and controls were defined by cause of death. Incident diagnoses were unascertained.'),
    '8481495|Red meat|Small intestine cancer': (7166, 'WRONG-OUTCOME', 'The red meat analysis compared small intestine cancer deaths with deaths from other causes.'),
}

# Item-specific estimates remain visible but cannot stand for the parent.
_COMPONENT = {
    '15456633|Omega-3 fatty acids|Colorectal cancer': (15883, 'EPA, DHA and the n-3 to n-6 ratio'),
    '17450470|Mineral supplements|Colorectal cancer': (18418, 'Individual mineral supplements'),
    '17805983|Processed meat intake|Pancreatic cancer': (19416, 'Individual processed meat items'),
    '2345705|Dairy|Colorectal cancer': (2570, 'Milk and cheese'),
    '27302247|Dairy|Colorectal cancer': (27335, 'Separate dairy foods'),
    '27302247|Processed meat intake|Colorectal cancer': (27364, 'Mortadella and sausage'),
    '28134423|Dairy|Stomach cancer': (27659, 'Cheese, milk and yogurt'),
    '29360624|Dairy|Liver and intrahepatic bile duct cancer': (28523, 'Milk, milk products and curd'),
    '29360624|Dairy|Liver hepatocellular carcinoma': (28549, 'Milk, milk products and curd'),
    '30955361|Red meat|Esophagus cancer': (29541, 'Beef and lamb'),
    '8370614|Dairy|Stomach cancer': (6671, 'Individual milk and cheese products'),
    '8370614|Processed meat intake|Stomach cancer': (6683, 'Individual processed meat items'),
    '3403062|Dairy|Colorectal cancer': (3757, 'Individual dairy foods'),
    '8823575|Alcohol|Gallstone disease / cholelithiasis': (7544, 'Wine, beer and spirits'),
    '9242476|Alcohol|Esophagus cancer': (8144, 'Beverage types and preparation methods'),
    '3965101|Alcohol|Pancreatic cancer': (4304, 'Wine-specific estimates only. The overall alcohol OR lacks confirmed coefficient uncertainty. These contrasts'),
    '2208109|Alcohol|Esophagus cancer': (2129, 'Wine-specific estimates with readable confidence limits'),
    '3000590|Alcohol|Liver and intrahepatic bile duct cancer': (3227, 'Beer, wine and liquor estimates with confidence limits'),
    '3000590|Alcohol|Liver hepatocellular carcinoma': (3241, 'Beer, wine and liquor estimates with confidence limits'),
    '3583451|Alcohol|Esophagus cancer': (3994, 'Cachaça cessation estimates with confidence limits'),
}

_BLOCK = {
    '7489774|Calcium|Stomach cancer': (4899, 'unreliable_ci', 'The calcium limits duplicate the simple sugar intervals and are inconsistent with the reported odds ratios.'),
    '7489774|Calcium|Stomach adenocarcinoma': (4876, 'unreliable_ci', 'Both calcium intervals duplicate the simple sugar intervals. The trend test cannot establish coefficient uncertainty.'),
    '3414657|Calcium|Colorectal cancer': (3792, 'one_tailed_interval', 'The source labels the reported calcium intervals as one-tailed.'),
    '3414657|Dairy|Colorectal cancer': (3813, 'one_tailed_interval', 'The source labels the reported dairy intervals as one-tailed.'),
    '9243126|Alcohol|Gallstone disease / cholelithiasis': (8254, 'inconsistent_coefficient_test', 'Reported P=0.062 conflicts with the Cox coefficient and standard error. No confidence limits were reported.'),
    '28566532|Alcohol|Pancreatic cancer': (27894, 'no_identified_comparator', 'Each alcohol category has a nonreference OR. The study supplies no comparator that establishes the direction.'),
    '19828467|Alcohol|Esophagus cancer': (21430, 'subtype_only', 'Separate squamous-cell and adenocarcinoma estimates cannot represent combined esophageal cancer.'),
    '19828467|Alcohol|Stomach cancer': (21464, 'subtype_only', 'Separate cardia and noncardia estimates cannot represent combined gastric cancer.'),
}
_SHR = {
    '29733831|Alcohol|Liver and intrahepatic bile duct cancer': 28903,
    '29733831|Alcohol|Liver hepatocellular carcinoma': 28927,
    '32615276|Alcohol|Liver and intrahepatic bile duct cancer': 30171,
    '32615276|Alcohol|Liver hepatocellular carcinoma': 30176,
    '30506586|Vitamin E|Liver hepatocellular carcinoma': 29208,
}


def _normalize(row):
    row.pop('missing_key_fields', None)
    row.update(policy.normalize(row))
    issues = policy.issues(row)
    if issues:
        row['missing_key_fields'] = issues
    row['policy_poolable'] = not issues


def _block(row, why):
    row['policy_poolable'] = False
    issues = row.setdefault('missing_key_fields', [])
    if why not in issues:
        issues.append(why)


def adjust(record):
    """Apply only audited corrections in place before selecting website rows."""
    cid = record['context_id']
    if record['final_status'] == 'EXCLUDE':
        return record
    if cid in _WRONG:
        key, code, reason = _WRONG[cid]
        record.update(eligibility='EXCLUDE', final_status='EXCLUDE', full_text_status='EXCLUDE',
                      exclusion_code='S2-'+code, reason=reason, poolable_after_policy=False,
                      extraction=None, additional_extractions=[], jbi=None, r3_override_question=str(key))
        return record
    primary = record['extraction']
    rows = [primary] + record.get('additional_extractions', [])
    if cid in _COMPONENT or cid in _BLOCK:
        if cid in _COMPONENT:
            key, items = _COMPONENT[cid]
            why = 'component_only'
            reason = items + ' cannot represent the combined exposure.'
        else:
            key, why, reason = _BLOCK[cid]
        for row in rows:
            if why == 'subtype_only' and row.get('total_n') == 120852:
                row['total_n'] = None
            if why == 'inconsistent_coefficient_test' and row.get('ci_method','').startswith('two-sided log-Wald CI from exact'):
                for field in ('ci_method','ci_level','ci_lower','ci_upper'):
                    row.pop(field, None)
                row['policy_derivations'] = [item for item in row.get('policy_derivations', [])
                                             if item['field']!='confidence_interval']
            if why in ('unreliable_ci','one_tailed_interval') and row.get('p_value_relation')=='derived_exact':
                for field in ('p_value_relation','p_value_method','p_value'):
                    row.pop(field, None)
                row['policy_derivations'] = [item for item in row.get('policy_derivations', [])
                                             if item['field']!='p_value']
            _block(row, why)
        record.update(reason=reason, r3_override_question=str(key))
    elif cid in _SHR:
        # Preserve the specific competing-risk estimand alongside the HR family.
        for row in rows:
            if row.get('effect_type') in ('sHR', 'SHR (sub-hazard ratio)') and row.get('missing_key_fields') == ['effect_type']:
                row.update(reported_effect_type=row['effect_type'], effect_type='HR',
                           hazard_estimand='Fine–Gray subdistribution hazard')
                _normalize(row)
        record['r3_override_question'] = str(_SHR[cid])
    elif cid == '18544914|Selenium|Stomach cancer':
        # Q20023 distinguishes the smoking-adjusted model from the matching
        # Analysis 1 pair. Never use the trend P for an individual quartile.
        primary.update(effect_type='OR', effect_size=6.3, ci_lower=2.95, ci_upper=13.5,
                       ci_level=95, total_n=386, cases=142, effect_is_adjusted=True,
                       adjusted_model='Analysis 2, adjusted for age, sex, hospital, sampling season and smoking',
                       comparison_group='Toenail selenium Q3', reference_group='Q1',
                       source_location='p. 232, Table 3, Analysis 2',
                       ci_provenance=dict(kind='reported confidence interval',level=95,
                                          same_model=True,same_estimate=True,same_stratum=True,two_sided=None))
        _normalize(primary)
        record.update(reason='Table 3 reports a smoking-adjusted Q3 versus Q1 toenail selenium OR of 6.3 (95% CI 2.95–13.5) for 142 cases and 244 controls.', r3_override_question='20023')
    elif cid == '11075886|Vitamin C|Stomach cancer':
        # Q11837/8 accepted the study sample, without separate marginal counts.
        primary.update(total_n=480, cases=120, exposure_measurement_type='dietary_intake',
                       source_location='p. 333, Table 6, adjusted vitamin C marginal row',
                       adjusted_model='Adjusted for age, sex, residence, urban/rural status, education, family history, BMI, total energy and alpha-carotene',
                       effect_is_adjusted=True)
        record['additional_extractions'] = [e for e in rows[1:] if e.get('effect_size') or e.get('ci_lower')]
        record.update(reason='The vitamin C marginal row gives OR 0.6 (0.3–1.0) for highest versus lowest intake. The study enrolled 120 cases and 360 controls and reports no separate marginal sample.',r3_override_question='11837')
    elif cid in ('25622477|Calcium|Colorectal cancer','25622477|Processed meat intake|Colorectal cancer','25622477|Red meat|Colorectal cancer'):
        # Enrollment totals are not model counts. Preserve CI-only pooling.
        primary.update(total_n=None, cases=None)
        record['r3_override_question'] = {'Calcium':'26399','Processed meat intake':'26410','Red meat':'26421'}[record['exposure']]
    else:
        return record
    usable = any(e.get('policy_poolable') for e in [record['extraction']]+record['additional_extractions'])
    quality = record.get('jbi') or {}
    pool = bool(usable and quality and quality.get('grade')!='Fair')
    status = 'INCLUDE_META' if pool else 'ELIGIBLE_NOT_POOLABLE'
    record.update(final_status=status, full_text_status=status, poolable_after_policy=pool)
    return record
