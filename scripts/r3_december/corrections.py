"""Parse a single source-scale Astra correction. No imputation or pooling here."""
from copy import deepcopy
import re

_NUM = r'(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?'
_COUNT = r'(?:\d{1,3}(?:,\d{3})+|\d+)(?!\d|\.\d)'
_RATIO = re.compile(r'\b(a?OR|a?HR|a?RR|IRR|MR|SHR|sHR)(?:[1-4]|[abc])?\b[†*]?\s*(?:[=:]\s*)?('+_NUM+r')\b')
_CI = re.compile(r'(?:(?P<level>\d{2}(?:\.\d+)?)\s*%\s*(?:mid-P exact )?)?'
                 r'(?:CI|CL|confidence (?:limits?|interval))\s*[:=]?\s*[\[(]?\s*'
                 r'([<≤≥>]?\s*'+_NUM+r')\s*(?:[-–—−,;]|to)\s*([<≤≥>]?\s*'+_NUM+r')',re.I)
_BARE = re.compile(r'\s*\(('+_NUM+r')\s*(?:[-–—−,;]|to)\s*('+_NUM+r')\)')
_P = re.compile(r'\bP(?:[ -]value)?\s*(?:([<>=≤≥]=?)\s*)?('+_NUM+r')(?![\d.]+\d)',re.I)
_N = re.compile(r'\bN\b\s*(?:is |of |[=:]\s*)?('+_COUNT+r')',re.I)
_CASES = re.compile(r'\b(?:cases|case count|events)\b\s*(?:of |is |[=:]\s*)?('+_COUNT+r')|'
                    r'(?<![.\d–-])\b('+_COUNT+r')\s+(?:(?:incident|total|contributing|categorical|sonographic|(?-i:[A-Z]{2,6})|esophageal|gastric|colon|rectal|colorectal|cancer)\s+){0,4}(?:cases|events|cancers)\b',re.I)
_MISS = r'(?:not (?:independently |explicitly |separately )?reported|unknown|unreported|unresolved|unavailable|unconfirmed|uncertain|unclear|cannot be established|unusable|missing)'
_JOIN = r'(?:\s*(?:=|:|is|are|with|as|was|were)\s*|\s+)'
# Single-estimate projections of compound verdicts. No mixing subgroups.
_SPECIAL = {
 '3428': 'Men, crude fibre >6.0 versus <3.2 g/day, age-adjusted RR 1.2, N and CI not reported.',
 '3430': 'Women, crude fibre >6.0 versus <3.2 g/day, age-adjusted RR 1.4, N and CI not reported.',
 '27333': 'Crude OR 0.28 (95% CI 0.13–0.60), p 0.001, N 518, cases 298, tomato consumption yes versus no.',
 '3664': 'Directly interviewed pairs, ≥120 g ethanol/day versus nondrinkers, RR 10.3 (95% CI 2.8–38.0), N 258, 129 cases, matched-pair categorical analysis, Table 2',
 '7588': 'Colon cancer, ≥24 versus 0 oz/month, age-adjusted RR 1.39 (1.05–1.83), N 7805, 328 cases, Table 5',
 '5856': 'Men, adjusted riboflavin Q4 vs Q1, OR 0.5, N 1475, cases 624, CI not reported',
 '7959': 'Model a, nonsmokers, moderate combined alcohol versus none/occasional, OR 1.08 (0.72–1.61), adjusted for age and gender. N and cases not reported.',
 '7960': 'Model a, nonsmokers, heavy combined alcohol versus none/occasional, OR 0.84 (0.24–2.95), adjusted for age and gender. N and cases not reported.',
 '3679': 'Directly interviewed pairs, N 258, 129 cases, ethanol B=0.008, two-sided p=0.005, no reported ratio or CI',
}
def _single(text, key):
    text=re.sub(r'\b(OR|RR|HR|IRR) \(95% CI\) ('+_NUM+r') \(',r'\1 \2 (95% CI ',text)
    if key in _SPECIAL:
        return _SPECIAL[key]
    if key in ('25436','25437'):
        return re.sub(r'Crude Cox HR .*?\. Multivariable','Multivariable',text)
    if key == '20961':
        return text.split(' and separate')[0]+', 350 cases, analytic N not reported'
    if key == '5862':
        return text.split('. Additional')[0]+', 418 cases, analytic N not reported'
    if key in ('1157','1171'):
        return text.split('. Adjusted')[0]
    if key == '3557':
        return text.split('. Women')[0]+', adjusted for smoking and serum cholesterol. N not reported'
    if key == '9971':
        return text.split('. Black men')[0]
    if key == '11903':
        return text.split('. Separately')[0]+', N and cases not reported'
    if key in ('7708','7753'):
        return text.split('. Women')[0]
    if key == '5266':
        return text.split('. Men <65')[0]
    if key in ('31278','31310','31311','31312','31313'):
        return text.split('. Model a')[0]
    # A primary explicitly identified after an introductory alternative wins.
    primary=re.split(r'(?i)(?:^|[.;|] )(?=primary(?: poolable)?(?: estimate| contrast)?[: ,])',text)
    if len(primary)>1 and _RATIO.search(primary[-1]) and _RATIO.search(primary[0]):
        text=primary[-1]
    if _RATIO.search(text):
        parts=re.split(r'\. (?=(?:Retain |Separate(?:ly)?[ ,]|Additional |Abstract and Results))',text)
        if _RATIO.search(parts[0]):
            return parts[0]
    return text

def _find(pat,s):
    return re.search(pat,s,re.I)

def _count(match):
    return int((match[1] or match[2]).replace(',','')) if match else None

def _counts(e,s,retain):
    n,c=_N.search(s),_CASES.search(s)
    if not retain or n:
        e['total_n']=_count(n)
    if not retain or c:
        e['cases']=_count(c)
    joint=_find(r'\bN\b(?:\s*,?\s*(?:and|or|/)\s*|,\s*)(?:contributing |analytic )?(?:cases|case count)\b.{0,45}?'+_MISS,s)
    if joint or _find(r'\bN\b'+_JOIN+_MISS+r'|\b(?:no confirmed|unreported|missing) (?:analytic |total )*N\b',s):
        e['total_n']=None
    if joint or _find(r'\b(?:cases|case count)\b'+_JOIN+_MISS+r'|\b(?:unreported|missing) (?:analytic |contributing )*cases\b',s):
        e['cases']=None
    if _find(r'\b(?:overall study|overall cohort|parent cohort) N\b',s) and not _find(r'analytic N\s*[=:]?\s*\d',s):
        e['total_n']=e['cases']=None

def _ci(e,s,ratio,retain):
    m=_CI.search(s)
    bare=_BARE.match(s,ratio.end()) if ratio else None
    if not m and not bare:
        if not retain or _find(r'\b(?:CI|limits)\b'+_JOIN+_MISS+r'|\bno (?:reported )?CI\b',s):
            e.update(ci_lower=None,ci_upper=None,ci_provenance=None)
        return
    level=float(m[1]) if m and m[1] else None
    lo,hi=m.groups()[1:] if m else bare.groups()
    def bound(v):
        return None if _find(r'[<>≤≥]',v) else float(v)
    e.update(ci_lower=bound(lo),ci_upper=bound(hi),ci_provenance=dict(
        kind='reported confidence interval',level=level,method='mid-P exact' if 'mid-p exact' in s.lower() else None,
        same_estimate=True,same_model=True,same_stratum=True,two_sided=None,supporting_text=s))

def _pvalue(e,s,retain):
    s=re.sub(r'×\s*10\s*\^?([⁻⁺⁰¹²³⁴⁵⁶⁷⁸⁹]+)',lambda m:'e'+m[1].translate(str.maketrans('⁻⁺⁰¹²³⁴⁵⁶⁷⁸⁹','-+0123456789')),s)
    missing=_find(r'\b(?:coefficient |exact |target )?p(?:[ -]value)?\b'+_JOIN+_MISS+r'|\bno (?:exact |coefficient )*p\b',s)
    if not retain or missing:
        e.update(p_value=None,p_value_provenance=None)
    if missing or _find(r'one[- ](?:sided|tailed)',s):
        e.update(p_value=None,p_value_provenance=None)
        return
    for m in _P.finditer(s):
        if _find(r'(?:trend|interaction|heterogeneity|omnibus|global|overall test|joint test|group comparison|chi.square|score-test)[,: ]*$',s[:m.start()]) or _find(r'^(?:\s+|\s*\()(?:for )?(?:trend|interaction|omnibus|global)',s[m.end():]):
            e.update(p_value=None,p_value_provenance=None)
            continue
        v=float(m[2])
        if v>1:
            continue
        op=m[1] or '='
        e['p_value']=v if op=='=' else op+m[2]
        e['p_value_provenance']=dict(exact=op=='=' and 0<v<1,two_sided=True if _find('two[- ]sided',s) else None,
             kind='coefficient' if _find('coefficient p',s) else 'reported p value',
             same_estimate=True,same_model=True,same_stratum=True,supporting_text=s)
        break

# Corrections naming a different model or population override a possibly
# incompatible base. Keep labels in the same source direction as the numbers.
_LABELS = {
 '1453': ('Table 2 footnote * adjustment','Sexes combined','B1 weekly drinking 3–7 drinks/day, 10 years before interview','Non-drinking'),
 '1534': ('Conditional logistic regression adjusted for folate and kilocalories','Men, rectal cancer','Fourth quartile of lifetime alcohol intake',None),
 '3491': ('Cox model adjusted for age, race, smoking, coffee, Quetelet index, cholesterol and education','Combined colorectal cancer','≥3 drinks/day','Abstainers'),
 '3940': (None,'Men','Heavy PUFA consumption','Light PUFA consumption'),
 '5294': ('Adjusted for age, BMI, energy and crude fiber','Men, all ages',None,None),
 '5707': ('Adjusted for total fat, age and physical activity','Endoscopy-restricted men','Energy-adjusted dietary fiber, exact contrast not reported',None),
 '6339': ('Polychotomous logistic regression adjusted for residence, age, education and profession','Nonsmoking men, esophageal cancer','≥60 drinks/week','<35 drinks/week'),
 '9399': (None,'Men, all ages','Western Q5','Q1'),
 '11559': (None,'Gastric cardia adenocarcinoma','Antioxidant index Q4','Q1'),
 '12628': ('Multivariate plus vitamin C','Entire colorectal analysis',None,None),
 '14126': (None,'All subjects',None,None),
 '31015': ('Adjusted unconditional logistic regression without imputation','Hp-negative participants','Ever drinking','Never drinking'),
 '3428': ('Age-adjusted','Men','Crude fibre >6.0 g/day','<3.2 g/day'),
 '3430': ('Age-adjusted','Women','Crude fibre >6.0 g/day','<3.2 g/day'),
 '6108': ('Adjusted for age, gender and SES',None,'Total alcohol >160 ml pure alcohol/month, 20 years before interview','Nondrinkers'),
 '6109': ('Adjusted for age, gender and SES',None,'Total alcohol >160 ml pure alcohol/month, 20 years before interview','Nondrinkers'),
 '1157': ('Matched univariate',None,None,None),
 '1171': ('Matched univariate',None,None,None),
 '1527': ('Univariate','Women, rectal cancer','1966 eggs <6 kg/year','≥6 kg/year'),
 '2041': ('Fat-adjusted conditional logistic regression','Men, rectal cancer','Total dietary fiber Q4','Q1'),
 '3557': ('Adjusted for smoking and serum cholesterol','Men','≤8.7 mg/L','>8.7 mg/L'),
 '3664': ('Matched-pair analysis, Table 2','Directly interviewed pairs','≥120 g ethanol/day','Nondrinkers'),
 '5266': ('Adjusted','Men, all ages','>6,360 IU','≤4,370 IU'),
 '5856': ('Adjusted','Men','Riboflavin Q4','Q1'),
 '5862': ('Adjusted',None,'15+ g/day','None'),
 '7588': ('Age-adjusted, Table 5','Colon cancer','≥24 oz/month','0 oz/month'),
 '7708': ('Adjusted','Men, colon cancer','≥300 g/month','Non-drinkers'),
 '7753': ('Adjusted','Men','≥300 g/month','Non-drinkers'),
 '7959': ('Model a, adjusted for age and gender','Nonsmokers','Moderate combined alcohol','None/occasional'),
 '7960': ('Model a, adjusted for age and gender','Nonsmokers','Heavy combined alcohol','None/occasional'),
 '9174': ('Adjusted','Colon cancer','Green tea ≥7 cups/day','Rarely'),
 '9971': ('Adjusted for age, area, smoking and alcohol','White men','Vitamin C supplement users','Never vitamin users'),
 '11903': ('Adjusted for age, study area, raw fruit and vegetable consumption, years of cigarette smoking, race and income','White and Black men combined, squamous cell esophageal cancer','≥8 drinks/week','<8 drinks/week'),
 '16766': ('Adjusted for age, sex, smoking, alcohol and BMI',None,'Serum folate per 2 mg/L decrease','2 mg/L higher'),
 '19360': ('Model b','Men and women combined','Eggs Q4 (median 0.8 serving/day)','Q1 (median 0.07 serving/day)'),
 '25001': ('Backward stepwise model, 22 variables',None,'Energy-adjusted egg intake in quartile form',None),
 '25013': ('Backward stepwise model, 22 variables',None,'Energy-adjusted magnesium intake in quartile form',None),
 '25436': ('Multivariable Cox',None,'<178.6 mL/d','Nonconsumers'),
 '25437': ('Multivariable Cox',None,'Per 100 mL/d higher tea intake',None),
}
for _k in ('22781','22789'):
    _LABELS[_k]=('Age- and sex-adjusted per Table 1 footnote, conflicting crude calculation in Methods',None,'>100 g/day','0–60 g/day')
for _k,_pairs in zip(('23122','23123','23125','23126'),('MZ CD','DZ CD','MZ UC','DZ UC')):
    _LABELS[_k]=('Conditional maximum likelihood, covariate adjustment not reported','Discordant '+_pairs+' pairs','High consumption of sausages and other processed meat',None)
for _k in ('28230','28245'):
    _LABELS[_k]=('Univariate','Tobacco <40 packs/year','Alcohol ≥30 g/day','<30 g/day')
for _k in ('31468','31484'):
    _LABELS[_k]=('Cox Model 6, adjusted for age, FU-albumin and FU-LSM',None,'Alcohol >30 g/day for men or >20 g/day for women','At or below threshold')
for _k in ('29793','29799'):
    _LABELS[_k]=('Model 1 adjusted','Derivation cohort','Significant alcohol use','No significant use')

def _labels(e,s,key):
    # Split on delimiters outside thousands groups. Avoid treating multi-model
    # comments and pooled retention instructions as the exposure label.
    if not _find(r'\b(?:respective|each|distinct estimates|both models|multiple contrasts)\b',s):
        for field in re.split(r'\s*\|\s*|,\s+|;\s+|\.\s+',s):
            pair=re.split(r'\s+(?:vs\.?|versus)\s+',field,flags=re.I)
            if len(pair)!=2 or _RATIO.search(field) or len(field)>175 or _find(r'\b(?:retain|adjusted for|CI|cases|coefficients?|inversion|lower versus higher|higher versus lower)\b',field):
                continue
            left,right=pair
            left=re.sub(r'^Primary[: ]+','',left,flags=re.I)
            right=right.rstrip('.')
            if left and right and not _find(r'\b(?:exclud|reference not reported)',right):
                e.update(comparison_group=left,reference_group=right)
                break
    model=_find(r'\b(?:adjusted for|adjustment for|adjusting for)\s+([^.|;]+)',s)
    if model:
        description=re.split(r',\s*(?:N\b|cases\b|(?:OR|HR|RR)\b|coefficient\b|inversion|lower_vs|higher_vs)',model[1])[0]
        if description and not re.search(r'\d$',description):
            e['adjusted_model']='Adjusted for '+description.strip()
    elif _find(r'\b(unadjusted|crude (?:OR|RR|HR)|univariate (?:OR|RR|HR))\b',s):
        e['adjusted_model']='Univariate' if 'univariate' in s.lower() else 'Unadjusted'
    if _find(r'\badjustment(?: model)? (?:is )?(?:not reported|unconfirmed|unspecified|not specified|unclear)\b',s):
        e['adjusted_model']=None
    if _find(r'\breference(?: category)? (?:is )?not (?:explicitly )?reported',s):
        e['reference_group']=None
    for name,v in zip(('adjusted_model','stratum','comparison_group','reference_group'),_LABELS.get(key,())):
        if v:
            e[name]=v
            if name=='stratum':
                e['subgroup']=v
    pipe=s.rsplit('|',1)
    if len(pipe)==2 and _find(r'^(?:multivariate|multivariable|age-|sex-|unadjusted|adjusted for)',pipe[-1].strip()):
        e['adjusted_model']=pipe[-1].strip()
    explicit_model=_find(r'\bModel\s*=\s*([^.|]+)',s)
    if explicit_model:
        e['adjusted_model']=explicit_model[1]
    if key in ('6398','6464','6465','6466','6433','6448'):
        e.update(exposure_measurement_type='dietary_intake',adjusted_model=None,source_location='Table 2',
                 stratum='Male HBV carriers',subgroup='Male HBV carriers',unit='IU',scale='Dietary intake quartiles')
    if key in ('27895','5707'):
        e['reference_group']=None
    if key in ('3664','7588','16766'):
        e['unit']={'3664':'g ethanol/day','7588':'oz/month','16766':'mg/L'}[key]
        e['scale']='Per 2 mg/L decrease' if key=='16766' else 'Categorical'
        e['comparison_type']=e['scale']
    if key in ('3664','7588'):
        e['source_location']='Table 2, p. 3844' if key=='3664' else 'Table 5'
    if key=='16766':
        e['exposure_measurement_type']='human_biospecimen'
    direction=_find(r'\b(lower_vs_higher|higher_vs_lower|per_unit_increase)\b',s)
    if direction:
        d=direction[1].lower()
    elif _find(r'(?:\binversion (?:true|required)|\binvert for pooling|lower versus higher|per [^,|]{1,25} decrease)',s):
        d='lower_vs_higher'
    elif _find(r'(?:\b(?:low|lowest|lower|medium|never)\s+(?:versus|vs)\s+(?:high|highest|higher|occasional)|[<≤]\s*\d[^|;]{0,25}?\s+(?:versus|vs)\s*[>≥])',s):
        d='lower_vs_higher'
    elif _find(r'(?:[>≥]\s*\d[^|;]{0,25}?\s+(?:versus|vs)\s*[<≤]|\b(?:high|highest|higher|ever|yes)\s+(?:versus|vs)\s+(?:low|lowest|lower|no|never))',s) or key in ('3664','7588','19360','31468','31484'):
        d='higher_vs_lower'
    elif _find(r'\bdirection(?: and inversion)? (?:are )?not reported',s):
        e.update(comparison_direction=None,needs_inversion=None)
        return
    else:
        if _find(r'\b(?:no inversion|inversion false)\b',s):
            e['needs_inversion']=False
        return
    e.update(comparison_direction=d,needs_inversion=d=='lower_vs_higher')

def apply_bundle(ex, text, *, key=''):
    """Return one corrected estimate in reported units, preserving the input."""
    e=deepcopy(ex or {})
    key=str(key)
    s=_single(' '.join((text or '').split()),key)
    if key=='6676':
        # A milk-only result cannot replace an overall-dairy estimate.
        e.update(effect_size=None,effect_type=None,total_n=None,cases=None,ci_lower=None,ci_upper=None,
                 ci_provenance=None,p_value=None,p_value_provenance=None,supporting_text=s)
        return e
    if not s or s in ('INCLUDE_META','ELIGIBLE_NOT_POOLABLE') or s.startswith('EXCLUDE'):
        return e
    ratio=_RATIO.search(s)
    if ratio and _find(r'\blog(?:arithmic)?[- ]?$',s[:ratio.start()]):
        ratio=None
        e.update(effect_size=None,effect_type=None,ci_lower=None,ci_upper=None,ci_provenance=None)
    # A status explanation can change model N without replacing an estimate.
    if s.startswith('ELIGIBLE_NOT_POOLABLE') and not ratio and not _find(r'no usable|without an aggregate|no recoverable',s):
        _counts(e,s,True)
        if key in ('27398','27410','24284','32231'):
            e['total_n']=None
        return e
    retain=bool(_find(r'\b(?:retain|preserve|keep|unchanged|as (?:in|reported by) [AB])\b',s))
    # Numeric-only count patches leave the estimate untouched.
    residue=re.sub(r'\b(?:total|analytic|N|and|cases|case count|participants|not reported|unknown|unavailable)\b|[0-9=,:.| ]','',s,flags=re.I)
    if not residue and (_N.search(s) or _CASES.search(s) or _find(r'\b(?:N|cases)\b',s)):
        _counts(e,s,True)
        return e
    if ratio:
        typ=ratio[1].lstrip('a')
        if typ=='MR' and 'RR-equivalent' in s:
            typ='RR'
        e.update(effect_type=typ,effect_size=float(ratio[2]))
    elif not retain or 'unusable as printed' in s or _find(r'\b(?:log[- ]?(?:hazard|odds)|coefficient [βB]?\s*=|no reported ratio|no ratio|no quantitative|no primary)',s):
        name=re.search(r'\b(OR|RR|HR|IRR)\b',s)
        e.update(effect_type=name[1] if name and _CI.search(s) else None,effect_size=None)
    _counts(e,s,retain and not ratio)
    if not ratio and _find(r'\blog[- ]?(?:OR|HR|RR|IRR)\b',s):
        e.update(effect_size=None,effect_type=None,ci_lower=None,ci_upper=None,ci_provenance=None)
    else:
        _ci(e,s,ratio,retain and not ratio)
    _pvalue(e,s,retain and not ratio)
    _labels(e,s,key)
    if e.get('ci_lower') == 0 or e.get('ci_upper') == 0:
        # The displayed zero is preserved in supporting_text. It is not a usable ratio bound.
        e.update(ci_lower=None,ci_upper=None,ci_provenance=None)
    e['supporting_text']=s
    if key in ('7625','7626','7627'):
        e.update(stratum='Squamous-cell carcinoma',subgroup='Esophageal squamous-cell carcinoma',
                 adjusted_model=None,source_location='Table II, p. 296',comparison_direction='higher_vs_lower',needs_inversion=False)
    if key in ('17141','17142','17160','17161'):
        e.update(total_n=660,cases=229)
    if key in ('33454','33455'):
        # Same probability-ratio definition as 33450, Section on parametric g-formula.
        e['effect_type']='RR'
    if key=='15178':
        e['ci_lower']=0.57
    if key in ('31554','31556'):
        e.update(comparison_group='Maternal plasma glycerophospholipid '+('DGLA' if key=='31554' else 'DHA')+' per 1 SD increase',reference_group=None,adjusted_model=None)
    if key in ('5443','5445','5446','5459','5461','5462') and e.get('p_value_provenance'):
        e['p_value_provenance']['two_sided']=True
    if key in ('606','8295','17617','28141'):
        e.update(ci_lower=None,ci_upper=None,ci_provenance=None)
    if key in ('9427','4304') or 'CI is inconsistent' in s:
        e.update(ci_lower=None,ci_upper=None,ci_provenance=None,p_value=None,p_value_provenance=None)
    if key=='12896':
        e['adjusted_model']=None
    if key in ('8145','11699','11701','11903','32903'):
        e.update(total_n=None,cases=None)
    return e
