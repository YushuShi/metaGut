"""Replay user-requested evidence without changing historical model records."""
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
from scripts.poolability_policy import sample_size_allows_pooling

VERSION = 'human-evidence-additions-v1'
CHECKPOINT = 'human_added_evidence/current_records.json'
REPOSITORY = Path(__file__).resolve().parents[1].name


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
        ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def is_addition(record):
    return record.get('decision_authority') == 'human_directed_inclusion'


def _load(combined_root):
    root = Path(combined_root)
    path = root / CHECKPOINT
    if not path.exists():
        return [], {}
    packet = json.loads(path.read_text())
    if packet.get('version') != VERSION or packet.get('repository') != REPOSITORY:
        raise ValueError('Unsupported human evidence addition checkpoint')
    entries = packet.get('entries')
    if not isinstance(entries, list):
        raise ValueError('Human evidence additions require an entries list')
    sources = {str(path): hashlib.sha256(path.read_bytes()).hexdigest()}
    seen = set()
    for entry in entries:
        row = entry.get('record') or {}
        cid = entry.get('context_id')
        disease = row.get('disease') or row.get('cancer')
        if not cid or cid in seen or cid != row.get('context_id'):
            raise ValueError('Missing, duplicate, or inconsistent addition identity')
        if cid != '|'.join((str(row.get('pmid') or ''), str(row.get('exposure') or ''), str(disease or ''))):
            raise ValueError('Addition context identity does not match its fields')
        seen.add(cid)
        if digest(row) != entry.get('record_sha256'):
            raise ValueError('Human evidence addition checksum mismatch')
        if not is_addition(row) or row.get('identification_method') != 'other_methods':
            raise ValueError('Addition requires explicit user authority and source')
        if row.get('final_status') != 'INCLUDE_META' or row.get('is_mendelian_randomization') or row.get('manual_review_pending'):
            raise ValueError('Unsupported or unresolved addition status')
        extraction = row.get('extraction') or {}
        values = [extraction.get(k) for k in ('total_n', 'effect_size', 'ci_lower', 'ci_upper')]
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values[1:]):
            raise ValueError('Addition has incomplete numerical evidence')
        n, effect, lower, upper = values
        if not sample_size_allows_pooling(extraction, n, ratio=True) or not 0 < lower <= effect <= upper or lower >= upper:
            raise ValueError('Addition has invalid numerical evidence')
        if extraction.get('effect_type') not in {'RR', 'HR', 'OR', 'IRR'} or str((row.get('jbi') or {}).get('grade')).casefold() not in {'good', 'moderate'}:
            raise ValueError('Human evidence addition failed pooling validation')
        documents = entry.get('source_documents')
        if not isinstance(documents, list) or not {'user_instruction', 'source_appraisal'} <= {d.get('role') for d in documents}:
            raise ValueError('Addition requires user instruction and source appraisal')
        for source in documents:
            relative = Path(source.get('path') or '')
            document = root.parent / relative
            if relative.is_absolute() or '..' in relative.parts or not document.resolve().is_relative_to(root.parent.resolve()):
                raise ValueError('Unsafe addition source path')
            if not document.is_file() or hashlib.sha256(document.read_bytes()).hexdigest() != source.get('sha256'):
                raise ValueError('Addition source document missing or changed')
            sources[str(document)] = source['sha256']
    return entries, sources


def source_digests(combined_root):
    return _load(combined_root)[1]


def apply_records(records, combined_root):
    entries, _ = _load(combined_root)
    for entry in entries:
        cid = entry['context_id']
        if cid in records and records[cid] != entry['record']:
            raise ValueError('Addition conflicts with existing evidence: ' + cid)
    result = deepcopy(records)
    audit = []
    for entry in entries:
        result[entry['context_id']] = deepcopy(entry['record'])
        audit.append({'context_id': entry['context_id'], 'record_sha256': entry['record_sha256'],
                      'version': VERSION, 'identification_method': 'other_methods', 'applied': True})
    return result, audit


def candidates_for_record(record):
    from scripts import reconcile_screening_tracks as reconcile
    return [reconcile.candidate(record, record['extraction'], 'human_directed_inclusion', 0)]


def decorate_row(row, record):
    if is_addition(record):
        row.update(decision_authority='human_directed_inclusion',
                   identification_method='other_methods',
                   human_added_evidence_version=VERSION,
                   reported_outcome=record.get('reported_outcome'),
                   source_appraisal_path=record.get('source_appraisal_path'))
        row['Reported Outcome'] = record.get('reported_outcome')
    return row
