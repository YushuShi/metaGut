# Incidence-endpoint appraisal

The review endpoint is a first diagnosis of primary cancer. A hazard-ratio
label is not sufficient: the modeled failure event must be verified.

- `16343942|Folic acid|Colorectal cancer`: the report describes cancer
  morbidity in a subcohort (alongside mortality), not a verified first cancer
  diagnosis endpoint. Exclude as `S2-WRONG-OUTCOME`.
- `28614215|BCAAs|Liver and intrahepatic bile duct cancer` and
  `28614215|BCAAs|Liver hepatocellular carcinoma`: the selected Cox result is
  cumulative HCC recurrence/development after treatment and is not separable
  primary cancer incidence. The authoritative combined record already blocks
  pooling; this checkpoint prevents the provisional UI from reviving the
  recurrence HR. Exclude as `S2-WRONG-OUTCOME`.
- `3256578|Alcohol|Esophagus cancer`: the selected case count was constructed
  from cancer deaths and substitutes mortality for incidence. Exclude as
  `S2-WRONG-OUTCOME`.

Historical screening packets are retained unchanged. These decisions are a
source-bound human-authority overlay applied before cache materialization.
