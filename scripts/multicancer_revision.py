"""Replay source-bound, manually reviewed multi-cancer evidence revisions."""
from copy import deepcopy
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
from scripts.poolability_policy import sample_size_allows_pooling

VERSION = 'multicancer-fulltext-2026-09-29-v1'
CHECKPOINT = 'multicancer_review/current_records.json'


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':'), allow_nan=False).encode()).hexdigest()


@lru_cache(maxsize=4)
def _packet(path, mtime, size):
    packet = json.loads(Path(path).read_text())
    if packet.get('version') != VERSION:
        raise ValueError('Unsupported multi-cancer revision packet')
    ids = set()
    for entry in packet['entries']:
        record = entry['record']
        cid = record['context_id']
        if cid in ids or entry['context_id'] != cid or entry['record_sha256'] != digest(record):
            raise ValueError('Invalid multi-cancer revision identity or checksum')
        ids.add(cid)
        if cid != '|'.join((record['pmid'], record['exposure'], record['cancer'])):
            raise ValueError('Revision identity does not match its disease/exposure')
        if record['final_status'] not in {'INCLUDE_META', 'ELIGIBLE_NOT_POOLABLE', 'EXCLUDE'}:
            raise ValueError('Invalid multi-cancer revision status')
        for estimate in [record.get('extraction'), *(record.get('additional_extractions') or [])]:
            if not estimate or estimate.get('manual_poolable') is False:
                continue
            vals = [estimate.get(k) for k in ('total_n','effect_size','ci_lower','ci_upper')]
            if any(isinstance(x,bool) or not isinstance(x,(int,float)) or not math.isfinite(x) for x in vals[1:]):
                raise ValueError('Poolable revision has incomplete numbers')
            n,e,lo,hi=vals
            ratio = str(estimate.get('effect_type') or '').upper() in {'RR','OR','HR','IRR'}
            if not sample_size_allows_pooling(estimate, n, ratio=ratio) or not 0<lo<=e<=hi or lo>=hi:
                raise ValueError('Poolable revision has incoherent numbers')
            if str((record.get('jbi') or {}).get('grade')).lower() not in {'good','moderate'}:
                raise ValueError('Revision cannot override the quality gate')
    return packet


def load(combined_root):
    root = Path(combined_root).parent
    path = Path(combined_root) / CHECKPOINT
    if not path.exists():
        return {'entries': [], 'source_documents': []}
    stat = path.stat()
    packet = _packet(str(path), stat.st_mtime_ns, stat.st_size)
    for source in packet['source_documents']:
        relative = Path(source['path'])
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('Unsafe multi-cancer source path')
        if hashlib.sha256((root / relative).read_bytes()).hexdigest() != source['sha256']:
            raise ValueError('Multi-cancer appraisal/source checksum changed: ' + source['path'])
    return packet


def is_revision(record):
    return record.get('multicancer_revision_version') == VERSION


def apply_records(records, combined_root):
    result = dict(records)
    audit = []
    for entry in load(combined_root)['entries']:
        result[entry['context_id']] = deepcopy(entry['record'])
        audit.append({'context_id': entry['context_id'], 'record_sha256': entry['record_sha256'],
                      'action': entry['action'], 'reason': entry['reason'], 'version': VERSION})
    return result, audit


def candidates_for_record(record):
    from scripts import reconcile_screening_tracks as reconcile
    if record.get('final_status') == 'EXCLUDE':
        return []
    return [reconcile.candidate(record, value, 'multicancer_source_review', index, source_index=index)
            for index,value in enumerate([record.get('extraction'), *(record.get('additional_extractions') or [])])
            if value]


def decorate_row(row, record):
    if is_revision(record):
        row.update(multicancer_revision_version=VERSION,
                   identification_method=record.get('identification_method'),
                   reported_outcome=record.get('reported_outcome'),
                   source_appraisal_path=record.get('source_appraisal_path'),
                   scientific_review_reason=record.get('reason'))
        row['Reported Outcome'] = (row.get('combined_source_extraction') or {}).get('reported_outcome') or record.get('reported_outcome')
        if (row.get('combined_source_extraction') or {}).get('manual_poolable') is False:
            row['manual_poolable'] = False
            row['display_only_reason'] = (row.get('combined_source_extraction') or {}).get('pooling_hold_reason') or record.get('reason')
    return row
