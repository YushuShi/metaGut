"""First-diagnosis endpoint rule for incident-cancer evidence."""

VERSION = "incident-diagnosis-endpoint-2026-09-19-v1"

PROMPT_RULE = """

INCIDENCE ENDPOINT RULE FOR TIME-TO-EVENT ESTIMATES:
For every HR (and any other survival/time-to-event estimate), identify the
modeled failure event rather than inferring the outcome from the effect label.
Include an HR only when time runs to a first diagnosis/incident primary cancer
event in people free of that cancer at baseline. Exclude time from diagnosis to
death, all-cause or cancer-specific mortality, overall/disease-free survival,
recurrence, progression, and generic morbidity or hospital-admission endpoints
that are not explicitly first cancer diagnosis, using S2-WRONG-OUTCOME. A paper
may discuss mortality or survival and still contribute a separately reported
incidence HR, but the selected estimate must itself model time to diagnosis.
"""
