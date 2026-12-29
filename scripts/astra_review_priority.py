"""Field corrections and holds from the saved December 28 Astra 6.3 Ultra findings.

Each key refers to one review question, never a PMID-wide substitution.
An unresolved item can have verified fields and an explicit hold at once.
"""
from copy import deepcopy

# The detailed source finding and locator accompany every key in choices.json.
HOLDS = {
    'C0092': 'Exposure contrast and timing need verification.',
    'C0147': 'Alcohol and micronutrient effects cannot be separated.',
    'C0203': 'No overall estimate or intervals for the extreme categories.',
    'C0400': 'Gallbladder cancer histology is unverified.',
    'C0441': 'Fermentation is unverified.',
    'C0442': 'Fermentation is unverified.',
    'C0757': 'Alcohol reference group and model adjustment are unverified.',
    'C0758': 'Model adjustment is unverified.',
    'C1093': 'New diagnoses versus deaths remains unresolved. Only 90% intervals were reported.',
    'C1105': 'Fair JBI. Full adjustment needs confirmation.',
    'C1168': 'Incident disease and uncertainty are unverified.',
    'C1169': 'Incident disease and uncertainty are unverified.',
    'C1258': 'Dietary recall before diagnosis is unverified.',
    'C1259': 'Dietary recall before diagnosis is unverified.',
    'C1284': 'Fermentation and dietary recall before diagnosis are unverified.',
    'C1673': 'No verified alcohol reference within glycaemic strata.',
    'C1730': 'Fermentation is unverified.',
    'C2130': 'The anatomical sites of the cholangiocarcinomas are unverified.',
    'C2157': 'Ductal histology is unverified.',
    'C2158': 'Ductal histology is unverified.',
    'C2218': 'The reported p-value does not establish a two-sided Wald test.',
    'C2229': 'Product-specific estimates cannot establish total dairy intake.',
    'C2299': 'The standardized incidence ratio does not compare alcohol intake levels.',
    'L087': 'The adjusted incidence odds ratio is unavailable.',
    'L089': 'The adjusted incidence odds ratio is unavailable.',
    'L128': 'Neither onset group has a verified hazard ratio.',
    'N06562103ced2': 'Serum ferritin timing and new diagnoses need verification.',
    'N0fbca5a27096': 'First episode and diet timing are unverified.',
    'N1f0168e1ff33': 'First gallstone diagnosis and alcohol recall period are unverified.',
    'N333003a21129': 'Timing and first occurrence in the second period are unverified.',
    'N40f103b68ef6': 'MASLD versus MetALD does not establish a direct alcohol contrast.',
    'N7514b8d7b4c1': 'Fair JBI and unresolved exposure timing.',
    'Na77f5adc43d1': 'The concurrent measurements establish prevalence only.',
    'Nad23f3ae95c0': 'First diagnosis and plasma collection timing are unverified.',
    'Nae64b25ad4d7': 'The timing of the dietary assessment is unverified.',
    'Nb9e00425393b': 'The combined endpoint cannot establish gallstone incidence.',
    'Ncbe415f85ec7': 'The plasma biomarker collection period is unverified.',
    'Ne1e559a637dd': 'Dietary recall before diagnosis is unverified.',
}

CHECKLISTS = {
    'C0757': 'YYYUYYYUUY', 'C0758': 'YYYUYYYUUY', 'C1105': 'UUUUYYYUUY',
    'N333003a21129': 'YYUYYYYYYUU', 'Ne1e559a637dd': 'YYUUYYYUUY',
    'N7514b8d7b4c1': 'UUUYYYYUUY',
}


def grade(codes):
    score = 100 * codes.count('Y') / len(codes)
    return dict(checklist_type='cohort' if len(codes) == 11 else 'case_control',
                answers={'q'+str(i+1):{'Y':'Yes','U':'Unclear','N':'No'}[ch]
                         for i,ch in enumerate(codes)}, score_percent=round(score,2),
                grade='Good' if score > 80 else 'Moderate' if score >= 51 else 'Fair')


def estimate(label, point=None, low=None, high=None, *, kind='OR', sex='Both',
             bio=False, n=None, cases=None, adjusted=False, p=None, **details):
    return dict(comparison_type=label, effect_type=kind, effect_size=point, gender=sex,
                ci_lower=low, ci_upper=high, total_n=n, cases=cases, p_value=p,
                exposure_measurement_type='human_biospecimen' if bio else 'dietary_intake',
                effect_is_adjusted=adjusted, needs_inversion=False, **details)


def reconcile(item):
    """Use the ChatGPT source for gaps, without substituting a rejected contrast."""
    key = item['review_id']
    candidates = deepcopy(item['estimates'])
    jbi = grade(CHECKLISTS[key]) if key in CHECKLISTS else item.get('jbi')
    # Missing quantitative results are recorded as pending, never zero.
    if key in ('L087','L089'):
        candidates = [estimate('Baseline serum concentration and incident NAFLD',
                               bio=True, n=537, cases=71, adjusted=True, design='cohort')]
    elif key == 'L128':
        candidates = [estimate('Current drinking versus below the study threshold',
                               kind='HR', cases=n, stratum=label, adjusted=True, design='cohort')
                      for label,n in [('Onset before age 50',50),('Onset at age 50 or later',481)]]
    elif key == 'L140':
        candidates[0].update(gender='Both', adjusted_model='Cox model, adjustment unspecified',
                             effect_is_adjusted=False)
    elif key == 'N06562103ced2':
        candidates = [estimate('Elevated serum ferritin',1.619,1.158,2.267,bio=True,adjusted=True),
                      estimate('Elevated serum ferritin',2.131,1.151,3.944,bio=True,adjusted=True,sex='Female')]
    elif key == 'N1f0168e1ff33':
        candidates = [estimate('Any alcohol in the past year versus none',0.90,0.41,1.98,
                               n=240,cases=120,adjusted=True,p=0.784)]
    elif key == 'N333003a21129':
        candidates = [estimate('Alcohol per 1 g/day increase',v,lo,hi,kind='HR',stratum=period,
                               unit='1 g/day',comparison_direction='per_unit_increase',
                               adjusted=True,p=p,n=n,cases=count,design='cohort')
                      for period,v,lo,hi,p,n,count in [('2019–2020',1.03,1.01,1.05,0.008,721,44),
                                                      ('2018–2019',1.01,0.98,1.04,0.38,712,22)]]
    elif key == 'N40f103b68ef6':
        candidates = [estimate('No verified alcohol intake contrast',kind=None,design='cohort')]
    elif key == 'N7514b8d7b4c1':
        candidates = [estimate('Top DASH quartile, reference unconfirmed',0.92,0.73,1.12,
                               n=306,cases=102,adjusted=True,adjusted_model='Further adjusted for dyslipidemia and BMI')]
    elif key == 'Ne1e559a637dd':
        candidates[0].update(gender='Both',adjusted_model='BMI, tea, physical exercise, hypertension, energy and MUFA',
                             effect_is_adjusted=True)
    elif key == 'Nad23f3ae95c0':
        candidates = [estimate('Plasma DHA Q4 versus Q1',0.41,0.17,0.97,bio=True,sex=None)]
    elif key == 'Ncbe415f85ec7':
        candidates = [estimate('Plasma DHPPA T3 versus T1',0.65,0.45,0.93,bio=True,adjusted=True)]
    elif key == 'Nae64b25ad4d7':
        candidates = [estimate('Dietary copper Q1 versus Q4',5.82,1.55,21.85,n=160,cases=80,
                               adjusted=True,p=0.009,comparison_direction='lower_vs_higher')]
        candidates[0]['needs_inversion'] = True
    elif key == 'N0fbca5a27096':
        candidates = [estimate('KIDMED ≤3, reference unconfirmed',6.449,1.595,26.075,p=0.009,sex=None)]
    elif key == 'Na77f5adc43d1':
        candidates = [estimate('No prospective serum 25(OH)D comparison verified',kind=None,bio=True,sex=None)]
    elif key == 'Nb9e00425393b':
        candidates = [estimate('No gallstones-only comparison verified',kind=None,sex=None)]
    elif key.startswith('C'):
        candidates = cancer_estimates(key, candidates)
    if not candidates:
        raise ValueError('Unmapped review: '+key)
    for ex in candidates:
        ex.setdefault('design', (item['estimates'] or [{}])[0].get('design'))
        ex['source_location'] = item['astra63']['location']
    return candidates, jbi, HOLDS.get(key)

def cancer_estimates(key, rows):
    if key in ('C0336','C0337'):
        rows[0].update(effect_is_adjusted=True, exposure_subtype='Miso soup')
        rows.append(estimate('High versus low tofu intake',0.9,0.2,3.51,adjusted=True,sex=None))
    elif key == 'C0092':
        rows[0].update(gender='Both',comparison_type='Toenail selenium, comparison unverified')
    elif key in ('C0441','C0442'):
        rows = [estimate('Pickled vegetables, comparison unverified',2.55,1.27,5.11)]
    elif key == 'C0533':
        rows = [estimate('More than 110 g/week, reference unverified',2.23,0.79,6.29,
                         kind='RR',sex='Female',adjusted=True)]
    elif key in ('C0618','C2228','C2264'):
        rows[0].update(gender='Female',total_n=None,cases=None,effect_is_adjusted=True)
        if key == 'C2264':
            rows.append(estimate('Heavy green tea intake, reference unverified',0.76,0.55,1.27,
                                 sex='Male',adjusted=True))
    elif key == 'C0757':
        rows = [estimate('Large consumption, current drinkers',1.58,0.98,2.57,n=365,cases=100),
                estimate('Large consumption, former drinkers',1.71,1.07,2.74,n=365,cases=100)]
    elif key == 'C0758':
        rows = [estimate('Frequent versus moderate or little dairy',1.19,0.75,1.89,n=365,cases=100)]
    elif key == 'C0840':
        # Equally adjusted all-case models in reported order. Do not substitute
        # ChatGPT's proximal-colon subset or optimize the observed effect.
        rows = [estimate('Dietary quercetin Q4 versus Q1',v,lo,hi,n=2664,cases=1163,
                         adjusted=True,adjusted_model='Model 3'+extra)
                for extra,v,lo,hi in [(' plus total fat',0.93,0.74,1.18),(' plus fiber',1.08,0.85,1.37),
                                      (' plus carotenoids',0.94,0.74,1.19),(' plus folate',0.96,0.76,1.22),
                                      ('',0.95,0.76,1.20)]]
    elif key == 'C1105':
        rows = [estimate('Dietary vitamin D ≥230 versus <110 IU/day',1.31,1.10,1.55,p=0.0024)]
    elif key in ('C1168','C1169','C2218'):
        rows[0].update(total_n=None,cases=None,effect_is_adjusted=True)
    elif key == 'C1258':
        rows = [estimate('Legumes >5 versus <1 serving/week',0.72,0.16,3.32,sex=None,p=0.673)]
    elif key == 'C1259':
        rows = [estimate('Olive oil >5 versus <1 serving/week',0.57,0.23,1.37,sex=None,p=0.205)]
    elif key == 'C1660':
        rows = [estimate('Dietary Score, highest versus lowest tertile',0.52,0.38,0.71,n=3394,cases=354,adjusted=True),
                estimate('Mediterranean Diet Score, 7–9 versus 0–3',0.32,0.22,0.46,n=3394,cases=354,adjusted=True)]
    elif key == 'C1673':
        rows = [estimate('Alcohol ≥5 days/week in normoglycaemia',1.13,1.002,1.27,kind='HR',sex=None,adjusted=True)]
    elif key == 'C2229':
        rows = [estimate(product,v,lo,hi,kind='RR',sex=None,adjusted=True)
                for product,v,lo,hi in [('Fermented milk, highest versus nonusers',0.89,0.60,1.33),
                                       ('Unfermented milk',0.86,0.57,1.29),('Cheese',0.88,0.59,1.33)]]
    elif key == 'C1093':
        # Never place 90% limits in the site's standard 95% fields.
        rows = [estimate('Drinkers versus nondrinkers, sigmoid colon',v,kind='RR',
                         sex=sex,reported_interval_90=[lo,hi])
                for sex,v,lo,hi in [('Male',4.38,1.75,10.97),('Female',1.92,1.13,3.26)]]
    elif key in ('C0400','C2130','C2157','C2158','C2299'):
        rows = [estimate(HOLDS[key],kind=None,sex=None)]
    return rows
