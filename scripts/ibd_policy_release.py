"""Derive an explicit compact source-policy release from sealed IBD evidence.

The original complete reconciliation is never rewritten. The standard-library
reader retains one source result at a time; publication and CSV intermediates
retain only the records needed for the new release and its review audit.
"""
from __future__ import annotations

import codecs
import copy
import csv
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

from scripts.screening_contract import digest_json
from scripts.jbi_review import assessment, crosses_jbi_threshold

POLICY_VERSION = 'full-text-unavailable-skip-2026-10-25-v1'
POLICY_GENERATION = 'source_skips_2026-10-25'
SKIP_CODE = 'USER-FULL-TEXT-UNAVAILABLE'
UNAVAILABLE_REASON = 'Official PubMed-to-PMC lookup has no available PMC article.'
USER_INSTRUCTION = ('If full text is not available, then just skip those articles. '
                    'Form a csv table in metaGut and record discrepancies for human review.')
_STREAM_HASH_KEY = '__stream_file_sha256__'


class _JsonStream:
    def __init__(self, source, chunk_size, max_value_characters):
        if chunk_size < 1 or max_value_characters < 1:
            raise ValueError('Streaming JSON bounds must be positive')
        self.source, self.chunk_size = source, chunk_size
        self.max_value_characters = max_value_characters
        self.buffer, self.position, self.eof = '', 0, False
        self.utf8 = codecs.getincrementaldecoder('utf-8')()
        self.decoder, self.hash = json.JSONDecoder(), hashlib.sha256()

    def fill(self):
        if self.eof:
            return False
        self.buffer = self.buffer[self.position:]
        self.position = 0
        raw = self.source.read(self.chunk_size)
        self.hash.update(raw)
        self.eof = not raw
        self.buffer += self.utf8.decode(raw, final=self.eof)
        return bool(raw)

    def peek(self):
        while self.position >= len(self.buffer) and not self.eof:
            self.fill()
        return self.buffer[self.position:self.position+1]

    def whitespace(self):
        while True:
            while self.position < len(self.buffer) and self.buffer[self.position] in ' \r\n\t':
                self.position += 1
            if self.position < len(self.buffer) or self.eof:
                return
            self.fill()

    def expect(self, symbol):
        self.whitespace()
        if self.peek() != symbol:
            raise ValueError('Malformed streaming JSON; expected ' + repr(symbol))
        self.position += 1

    def value(self, *, key=False):
        self.whitespace()
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buffer, self.position)
            except json.JSONDecodeError as exc:
                if len(self.buffer) - self.position > self.max_value_characters:
                    raise ValueError('One JSON value exceeds the configured streaming bound') from exc
                if self.eof:
                    raise ValueError('Incomplete or malformed streaming JSON value') from exc
                self.fill()
                continue
            if end - self.position > self.max_value_characters:
                raise ValueError('One JSON value exceeds the configured streaming bound')
            # A number can be syntactically valid at a chunk boundary before
            # its remaining digits/exponent arrive. Require a real delimiter.
            if end == len(self.buffer) and not self.eof:
                self.fill()
                continue
            following = self.buffer[end:end+1]
            allowed = ' \r\n\t,]}' + (':' if key else '')
            if following and following not in allowed:
                if not self.eof:
                    if len(self.buffer) - self.position > self.max_value_characters:
                        raise ValueError('One JSON value exceeds the configured streaming bound')
                    self.fill()
                    continue
                raise ValueError('Invalid delimiter after streaming JSON value')
            self.position = end
            return value


def iter_json_array_items(path, key='results', *, chunk_size=65536,
                          max_value_characters=32*1024*1024, metadata=None):
    """Yield one top-level array value, keeping all other small header fields.

    Exhaust the iterator to finish verification. Afterwards ``metadata`` also
    contains ``__stream_file_sha256__`` for the exact source bytes. It never
    contains the target array. UTF-8, escaped strings and scalar boundaries may
    span arbitrary chunks; trailing material and duplicate header keys fail.
    """
    metadata = {} if metadata is None else metadata
    if metadata:
        raise ValueError('Streaming metadata destination must initially be empty')
    found, seen = False, set()
    with Path(path).open('rb') as source:
        stream = _JsonStream(source, chunk_size, max_value_characters)
        stream.expect('{')
        stream.whitespace()
        if stream.peek() != '}':
            while True:
                name = stream.value(key=True)
                if not isinstance(name, str) or name in seen or name == _STREAM_HASH_KEY:
                    raise ValueError('Invalid or duplicate streaming JSON header key')
                seen.add(name)
                stream.expect(':')
                if name == key:
                    found = True
                    stream.expect('[')
                    stream.whitespace()
                    if stream.peek() != ']':
                        while True:
                            yield stream.value()
                            stream.whitespace()
                            if stream.peek() == ']':
                                break
                            stream.expect(',')
                    stream.expect(']')
                else:
                    metadata[name] = stream.value()
                stream.whitespace()
                if stream.peek() == '}':
                    break
                stream.expect(',')
        stream.expect('}')
        stream.whitespace()
        if stream.peek():
            raise ValueError('Trailing data after streaming JSON object')
        if not found:
            raise ValueError('Streaming JSON lacks the requested top-level array')
        metadata[_STREAM_HASH_KEY] = stream.hash.hexdigest()


def _read(path):
    value = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError('Required release evidence must contain an object')
    return value


def _sha(path):
    checksum = hashlib.sha256()
    with Path(path).open('rb') as source:
        for chunk in iter(lambda: source.read(1024*1024), b''):
            checksum.update(chunk)
    return checksum.hexdigest()


def _verify_digest(value, field='receipt_digest'):
    if value.get(field) != digest_json({key: item for key, item in value.items() if key != field}):
        raise ValueError('Release evidence digest changed')


def _immutable_json(path, value):
    raw = (json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(',', ':'), allow_nan=False) + '\n').encode('utf-8')
    path = Path(path)
    if path.exists():
        if path.read_bytes() != raw:
            raise ValueError('Immutable policy-generation artifact changed: ' + path.name)
        return hashlib.sha256(raw).hexdigest()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_bytes(raw)
    temporary.replace(path)
    return hashlib.sha256(raw).hexdigest()


def verified_unavailable_articles(run):
    """Prove exact source-unavailable CSV contexts, never infer from blank PMCID."""
    run = Path(run)
    csv_path = run/'reconciliation/human_review.csv'
    with csv_path.open(newline='', encoding='utf-8') as source:
        human = list(csv.DictReader(source))
    by_context = {}
    for row in human:
        cid, pmid = row.get('context_id'), str(row.get('pmid') or '')
        if not cid or cid in by_context or not pmid.isdigit():
            raise ValueError('Human-review source has duplicate/invalid context identity')
        by_context[cid] = row
    proofs = defaultdict(list)
    for path in sorted((run/'reconciliation/astra').glob('*/source/*/attempt-*.json')):
        operation = _read(path)
        request, response = operation.get('request') or {}, operation.get('response') or {}
        article = request.get('article') or {}
        cid = article.get('context_id')
        if cid not in by_context:
            continue
        if (operation.get('status') != 'complete'
                or operation.get('request_digest') != digest_json(request)
                or path.parent.name != operation.get('request_digest')
                or operation.get('response_digest') != digest_json(response)):
            raise ValueError('Source-unavailability operation is incomplete or changed')
        proof = response.get('receipts')
        pmid = by_context[cid]['pmid']
        if (str(article.get('pmid')) != pmid or article.get('pmcid') not in (None, '')
                or response.get('status') != 'unavailable' or response.get('verified') is not True
                or response.get('reason') != UNAVAILABLE_REASON
                or not isinstance(proof, dict) or proof.get('route') != 'NCBI ELink pubmed_pmc'
                or str(proof.get('pmid')) != pmid):
            raise ValueError('Source skip lacks exact verified official PubMed-to-PMC unavailability')
        proofs[cid].append({'path': str(path.relative_to(run)), 'sha256': _sha(path),
                            'request_digest': operation['request_digest'],
                            'response_digest': operation['response_digest'],
                            'reason': response['reason'], 'availability_scope': 'official_PubMed_to_PMC_lookup'})
    if not by_context or set(proofs) != set(by_context):
        raise ValueError('Every unavailable human-review context needs its own verified source receipt')
    articles = {}
    for cid, row in by_context.items():
        if str(row.get('full_text_available')).strip().lower() != 'false':
            raise ValueError('Human-review availability contradicts verified source evidence')
        item = articles.setdefault(row['pmid'], {'pmid': row['pmid'],
                                                'original_human_context_ids': [], 'source_receipts': []})
        item['original_human_context_ids'].append(cid)
        item['source_receipts'].extend(proofs[cid])
    for item in articles.values():
        item['original_human_context_ids'].sort()
        item['source_receipts'].sort(key=lambda value: value['path'])
    return articles, by_context, {'path': 'reconciliation/human_review.csv', 'sha256': _sha(csv_path)}


def apply_article_source_skip(record, article_proof):
    """Copy one complete source row and override only derived policy disposition."""
    result = copy.deepcopy(record)
    prior_fields = ('final_status', 'full_text_status', 'final_classification', 'eligibility',
                    'reason', 'exclusion_code', 'display', 'display_eligible', 'pool', 'poolable',
                    'scientific_pooling_eligible', 'manual_review_pending', 'final_decision_source')
    result['source_availability_policy'] = {
        'policy_version': POLICY_VERSION, 'scope': 'article', 'pmid': article_proof['pmid'],
        'policy_id': POLICY_VERSION, 'user_instruction': USER_INSTRUCTION,
        'availability_scope': 'official_PubMed_to_PMC_lookup', 'reason': UNAVAILABLE_REASON,
        'source_receipts': copy.deepcopy(article_proof['source_receipts']),
        'original_disposition': {field: copy.deepcopy(record.get(field)) for field in prior_fields},
        'raw_pipeline_and_astra_records_preserved': True,
    }
    result.update(final_status='EXCLUDE', full_text_status='EXCLUDE', final_classification='exclude',
                  eligibility='EXCLUDE', exclusion_code=SKIP_CODE,
                  reason='Skipped at article level under the user source-availability policy: ' + UNAVAILABLE_REASON,
                  display=False, display_eligible=False, pool=False, poolable=False,
                  scientific_pooling_eligible=False, manual_poolable=False,
                  manual_review_pending=False, operational_pending=False,
                  policy_skip=True, final_decision_source='user_source_availability_policy')
    return result


def validate_source_context_bindings(run, records):
    """Bind unavailable operations to every original human-review context.

    Accept native streamed results or the immutable compact policy projection.
    This read-only check returns a separate report and changes no generation.
    """
    run = Path(run).resolve()
    articles, human, human_source = verified_unavailable_articles(run)
    operations = {}
    for article in articles.values():
        for proof in article['source_receipts']:
            path = run/proof['path']
            operation = _read(path)
            cid = operation['request']['article']['context_id']
            expected = run/'reconciliation/astra'/digest_json(cid)/'source'/operation['request_digest']/path.name
            if path != expected or not path.name.startswith('attempt-') or _sha(path) != proof['sha256']:
                raise ValueError('Unavailable source operation has a non-native context path')
            operations.setdefault(cid, []).append((proof, operation))
    seen, checked = set(), []
    for record in records:
        cid = record.get('context_id') if isinstance(record, dict) else None
        if cid not in human:
            continue
        if cid in seen:
            raise ValueError('Unavailable human-review context occurs more than once')
        seen.add(cid)
        row = human[cid]
        original = record.get('source_availability_policy', {}).get('original_disposition')
        if original is not None:
            policy = record['source_availability_policy']
            if policy.get('policy_id') != POLICY_VERSION or str(policy.get('pmid')) != row['pmid']:
                raise ValueError('Policy projection has another source-availability identity')
        else:
            original = record
        audit = record.get('reconciliation') or {}
        if (str(record.get('pmid')) != row['pmid'] or original.get('manual_review_pending') is not True
                or original.get('final_decision_source') != 'human_review'
                or audit.get('full_text_available') is not False
                or audit.get('full_text_required') is not True
                or audit.get('unresolved_reason') != row.get('unresolved_reason')):
            raise ValueError('Unavailable context is detached from original human-review disposition')
        matches = []
        for proof, operation in operations.get(cid, []):
            request_article = operation['request']['article']
            disease = record.get('disease') or record.get('cancer')
            if (request_article.get('exposure') != record.get('exposure')
                    or (request_article.get('disease') or request_article.get('cancer')) != disease
                    or any(request_article.get(key) != record.get(key) for key in ('title', 'doi'))):
                raise ValueError('Unavailable source request article differs from its sealed context')
            refs = [ref for ref in audit.get('receipts', []) if isinstance(ref, dict)
                    and Path(str(ref.get('path') or '')).resolve() == (run/proof['path']).resolve()
                    and ref.get('request_digest') == proof['request_digest']
                    and ref.get('response_digest') == proof['response_digest']]
            if len(refs) == 1 and audit.get('full_text_source') == operation['response']:
                matches.append(proof)
        if len(matches) != 1:
            raise ValueError('Unavailable context lacks one exact sealed source-operation reference')
        checked.append({'context_id': cid, 'pmid': row['pmid'], **matches[0]})
    if seen != set(human):
        raise ValueError('Unavailable human-review contexts are missing from the supplied source records')
    report = {'schema_version': 1, 'kind': 'source_unavailability_context_binding_validation',
              'campaign': run.name, 'policy_id': POLICY_VERSION, 'validated_contexts': len(checked),
              'validated_articles': len(articles), 'human_review_source': human_source,
              'bindings': sorted(checked, key=lambda row: row['context_id']), 'valid': True}
    report['receipt_digest'] = digest_json(report)
    return report


_NUMERIC_FIELDS = ('effect_type', 'effect_size', 'ci_lower', 'ci_upper', 'p_value', 'total_n', 'cases')
_METADATA_FIELDS = ('comparison_type', 'comparison_direction', 'comparison_group', 'reference_group',
                    'unit', 'scale', 'adjusted_model', 'subgroup', 'stratum', 'design', 'timing',
                    'exposure_measurement_type')
_MISSING = (None, '')


def _label(record):
    if not isinstance(record, dict):
        return ''
    return next((record.get(key) for key in ('final_classification', 'final_status', 'full_text_status',
                                             'eligibility', 'decision') if record.get(key) not in _MISSING), '')


def _extract(record):
    return record.get('extraction') or {} if isinstance(record, dict) else {}


def _jbi(record):
    return assessment(record) if isinstance(record, dict) else {}


def _rounds(record, track):
    rounds = (record.get('pipeline_rounds') or {}).get(track) or {}
    return (rounds.get('round2') or rounds.get('second') or {},
            rounds.get('round3') or rounds.get('full_text') or {})


def _field_differences(left, right, fields):
    output = {}
    for field in fields:
        a, b = left.get(field), right.get(field)
        a, b = (None if a in _MISSING else a), (None if b in _MISSING else b)
        if a != b:
            output[field] = {'chatgpt': a, 'validation': b}
    return output


def discrepancy_details(record):
    """Preserve saved differences, limiting JBI flags to changes in eligibility."""
    pair = record.get('pipeline_records') or {}
    left, right = pair.get('chatgpt') or {}, pair.get('validation') or {}
    p2, p3 = _rounds(record, 'chatgpt')
    v2, v3 = _rounds(record, 'validation')
    details = {}
    for stage, a, b in (('final', left, right), ('r2', p2, v2), ('r3', p3, v3)):
        fields = {}
        if _label(a) != _label(b):
            fields['classification'] = {'chatgpt': _label(a), 'validation': _label(b)}
        if (a.get('exclusion_code') or '') != (b.get('exclusion_code') or ''):
            fields['exclusion_code'] = {'chatgpt': a.get('exclusion_code'),
                                        'validation': b.get('exclusion_code')}
        numeric = _field_differences(_extract(a), _extract(b), _NUMERIC_FIELDS)
        metadata = _field_differences(_extract(a), _extract(b), _METADATA_FIELDS)
        if numeric:
            fields['quantitative'] = numeric
        if metadata:
            fields['metadata_text'] = metadata
        for key in ('additional_extractions', 'additional_records'):
            av, bv = a.get(key) or _extract(a).get(key) or [], b.get(key) or _extract(b).get(key) or []
            if av != bv:
                fields[key] = {'chatgpt': copy.deepcopy(av), 'validation': copy.deepcopy(bv)}
        if crosses_jbi_threshold(a, b):
            fields['jbi'] = {'chatgpt': copy.deepcopy(_jbi(a)), 'validation': copy.deepcopy(_jbi(b))}
        if fields:
            details[stage] = fields
    audit = record.get('reconciliation') or {}
    if audit.get('additional_reviews') is not None:
        details['additional_review_flag'] = audit.get('additional_review_trigger') or 'additional_reviews'
    return details


def _cell(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')) if isinstance(value, (dict, list)) else value


def discrepancy_row(original, derived, differences, human=None):
    audit = original.get('reconciliation') or {}
    pair = original.get('pipeline_records') or {}
    row = {key: original.get(key) or '' for key in ('context_id', 'exposure', 'pmid', 'title', 'doi', 'publication_year')}
    row['disease'] = original.get('disease') or original.get('cancer') or ''
    row.update(original_final_classification=original.get('final_classification'),
               final_classification=derived.get('final_classification'),
               final_decision_source=derived.get('final_decision_source'),
               policy_skip=derived.get('policy_skip') is True,
               policy_exclusion_code=derived.get('exclusion_code') if derived.get('policy_skip') else '',
               source_availability=('verified_no_PMC_article' if derived.get('policy_skip') else
                                    'verified_full_text' if audit.get('full_text_available') is True else 'not_required_or_not_checked'),
               source_availability_reason=UNAVAILABLE_REASON if derived.get('policy_skip') else '',
               differences_json=_cell(differences), additional_review_flag='additional_review_flag' in differences)
    for track in ('chatgpt', 'validation'):
        final = pair.get(track) or {}
        r2, r3 = _rounds(original, track)
        for stage, item in (('final', final), ('r2', r2), ('r3', r3)):
            prefix = track + '_' + stage + '_'
            row[prefix+'decision'] = _label(item)
            row[prefix+'reason'] = item.get('reason') or item.get('rationale') or ''
            row[prefix+'exclusion_code'] = item.get('exclusion_code') or ''
        extraction, quality = _extract(final), _jbi(final)
        for field in _NUMERIC_FIELDS + _METADATA_FIELDS:
            row[track+'_'+field] = extraction.get(field)
        row[track+'_jbi_grade'] = quality.get('grade')
        row[track+'_jbi_score_percent'] = quality.get('score_percent')
        row[track+'_jbi_answers'] = _cell(quality.get('answers') or {})
        row[track+'_r2_extraction_json'] = _cell(_extract(r2))
        row[track+'_r2_jbi_json'] = _cell(_jbi(r2))
        row[track+'_r3_extraction_json'] = _cell(_extract(r3))
        row[track+'_r3_jbi_json'] = _cell(_jbi(r3))
    for stage in ('abstract', 'full_text'):
        decision = audit.get('astra_'+stage) or {}
        for field in ('decision', 'reason', 'confidence'):
            row['astra_'+stage+'_'+field] = decision.get(field)
    if derived.get('policy_skip'):
        status = 'skipped_source_policy_audit'
    elif derived.get('manual_review_pending'):
        status = 'eligibility_review_pending'
    elif str(original.get('final_decision_source') or '').startswith('astra_'):
        status = 'resolved_by_astra_audit'
    else:
        status = 'detail_discrepancy_nonblocking'
    row.update(review_status=status, eligibility_review_blocking=bool(derived.get('manual_review_pending')),
               human_review_decision=(human or {}).get('human_review_decision') or '',
               human_review_notes=(human or {}).get('human_review_notes') or '')
    return row


def _table(columns, rows, binding, kind):
    value = {'schema_version': 1, 'kind': kind, 'csv_authored': False,
             'columns': columns, 'rows': rows, 'row_count': len(rows),
             'source_binding': binding}
    value['receipt_digest'] = digest_json(value)
    return value


def prepare_source_skip_release(run, generation=None, *, expected_source_sha=None,
                                expected_counts=None, chunk_size=65536):
    """Create immutable, source-bound policy/CSV intermediates when authorized.

    This is an explicit operation, never called by module import. It performs
    no inference, creates no CSV, and does not rewrite native screening,
    reconciliation, human-work or published-cache artifacts.
    """
    run = Path(run).resolve()
    generation = Path(generation) if generation is not None else run/'policy_generations'/POLICY_GENERATION
    generation = generation.resolve()
    try:
        generation.relative_to(run/'policy_generations')
    except ValueError as exc:
        raise ValueError('Policy generation must be isolated under this run') from exc
    source_path = run/'reconciliation/combined_final_screening.json'
    seal_path = run/'stage_receipts/reconcile.json'
    seal = _read(seal_path)
    _verify_digest(seal)
    if seal.get('stage') != 'reconcile' or seal.get('campaign') != run.name:
        raise ValueError('Source stage seal belongs to another stage or campaign')
    source_sha = (seal.get('outputs') or {}).get('run:reconciliation/combined_final_screening.json')
    if not source_sha or expected_source_sha is not None and expected_source_sha != source_sha:
        raise ValueError('Original reconciliation is not bound to the expected stage seal')
    existing_manifest = generation/'generation_manifest.json'
    if existing_manifest.exists():
        saved = _read(existing_manifest)
        _verify_digest(saved)
        if saved['source_reconciliation']['sha256'] != source_sha or _sha(source_path) != source_sha:
            raise ValueError('Original reconciliation changed after the policy generation')
        old_binding = saved['source_reconciliation']
        if (_sha(seal_path) != old_binding['stage_receipt_sha256']
                or _sha(run/old_binding['human_review_source']['path']) != old_binding['human_review_source']['sha256']):
            raise ValueError('Original policy input evidence changed after the generation')
        for proof in old_binding.get('source_unavailability_receipts', []):
            if _sha(run/proof['path']) != proof['sha256']:
                raise ValueError('Source-unavailability evidence changed after the generation')
        for relative, checksum in saved['artifacts'].items():
            if _sha(generation/relative) != checksum:
                raise ValueError('Immutable policy-generation artifact changed')
        return saved
    article_proofs, human, human_source = verified_unavailable_articles(run)
    binding = {'path': 'reconciliation/combined_final_screening.json', 'sha256': source_sha,
               'stage_receipt_path': 'stage_receipts/reconcile.json', 'stage_receipt_sha256': _sha(seal_path),
               'human_review_source': human_source, 'policy_version': POLICY_VERSION,
               'policy_id': POLICY_VERSION, 'user_instruction': USER_INSTRUCTION,
               'source_unavailability_receipts': sorted(
                   [proof for article in article_proofs.values() for proof in article['source_receipts']],
                   key=lambda value: value['path'])}
    metadata, projected, discrepancy_rows = {}, [], []
    by_article = {pmid: {'pmid': pmid, 'context_ids': [], 'exposures': set(), 'diseases': set(),
                          'prior_displayed_context_count': 0, 'prior_poolable_context_count': 0,
                          'prior_classifications': Counter(), 'title': '', 'doi': '', 'publication_year': ''}
                  for pmid in article_proofs}
    total = skipped = prior_display = prior_pool = display = pool = pending = operational = 0
    final_counts = Counter()
    for original in iter_json_array_items(source_path, chunk_size=chunk_size, metadata=metadata):
        if not isinstance(original, dict) or not original.get('context_id'):
            raise ValueError('Original reconciliation contains an invalid result record')
        total += 1
        pmid = str(original.get('pmid') or '')
        prior_display += bool(original.get('display'))
        prior_pool += bool(original.get('pool'))
        derived = original
        if pmid in article_proofs:
            skipped += 1
            derived = apply_article_source_skip(original, article_proofs[pmid])
            item = by_article[pmid]
            item['context_ids'].append(original['context_id'])
            item['exposures'].add(original.get('exposure') or '')
            item['diseases'].add(original.get('disease') or original.get('cancer') or '')
            item['prior_displayed_context_count'] += bool(original.get('display'))
            item['prior_poolable_context_count'] += bool(original.get('pool'))
            item['prior_classifications'][original.get('final_classification') or 'unresolved'] += 1
            for field in ('title', 'doi', 'publication_year'):
                item[field] = item[field] or original.get(field) or ''
        display += bool(derived.get('display'))
        pool += bool(derived.get('pool'))
        pending += bool(derived.get('manual_review_pending'))
        operational += bool(derived.get('operational_pending'))
        final_counts[derived.get('final_classification') or 'unresolved'] += 1
        if derived.get('display') or derived.get('policy_skip'):
            projected.append(derived)
        differences = discrepancy_details(original)
        if differences or derived.get('policy_skip') or original.get('manual_review_pending'):
            discrepancy_rows.append(discrepancy_row(original, derived, differences,
                                                     human.get(original['context_id'])))
    if metadata[_STREAM_HASH_KEY] != source_sha:
        raise ValueError('Original reconciliation bytes differ from the sealed release artifact')
    if (metadata.get('sealed') is not True or metadata.get('operational_errors')
            or operational or (metadata.get('summary') or {}).get('candidate_contexts') != total):
        raise ValueError('Policy derivation requires a complete operationally sealed reconciliation')
    if any(not row['context_ids'] for row in by_article.values()):
        raise ValueError('A verified unavailable article is absent from the original reconciliation')
    source_total = total
    summary = {'source_total_contexts': source_total, 'final_classifications': dict(final_counts),
               'displayed_contexts': display, 'poolable_contexts': pool,
               'human_review_pending_contexts': pending, 'operational_errors': operational,
               'policy_skipped_articles': len(article_proofs), 'policy_skipped_contexts': skipped,
               'suppressed_display_contexts': prior_display-display,
               'suppressed_poolable_contexts': prior_pool-pool,
               'detail_discrepancy_rows': len(discrepancy_rows)}
    for field, expected in (expected_counts or {}).items():
        if summary.get(field) != expected:
            raise ValueError('Policy generation count differs from expected ' + field)
    projection = {'schema_version': 1, 'kind': 'compact_publication_projection',
                  'native_full_reconciliation': False, 'partial_results_projection': True,
                  'campaign': run.name, 'policy_version': POLICY_VERSION,
                  'policy_id': POLICY_VERSION, 'user_instruction': USER_INSTRUCTION,
                  'source_total_contexts': source_total, 'source_reconciliation': binding,
                  'source_summary': metadata.get('summary'), 'summary': summary,
                  'projection_counts': {'records': len(projected), 'surviving_display_records': display,
                                        'skipped_records': skipped},
                  'results': projected}
    projection['projection_digest'] = digest_json(projection)
    discrepancy_rows.sort(key=lambda row: (row['pmid'], row['disease'], row['exposure'], row['context_id']))
    priority_columns = ['context_id', 'disease', 'exposure', 'pmid', 'title', 'doi', 'publication_year',
                        'original_final_classification', 'final_classification', 'final_decision_source',
                        'policy_skip', 'review_status', 'eligibility_review_blocking',
                        'source_availability', 'source_availability_reason', 'policy_exclusion_code']
    editable = ['human_review_decision', 'human_review_notes']
    columns = priority_columns + sorted(set().union(*(row.keys() for row in discrepancy_rows))
                                        - set(priority_columns) - set(editable)) + editable
    discrepancies = _table(columns, discrepancy_rows, binding, 'discrepancy_csv_intermediate')
    skipped_rows = []
    for pmid in sorted(by_article, key=int):
        item = by_article[pmid]
        skipped_rows.append({
            'pmid': pmid, 'title': item['title'], 'doi': item['doi'], 'publication_year': item['publication_year'],
            'context_count': len(item['context_ids']), 'context_ids': '\n'.join(sorted(item['context_ids'])),
            'exposures': '\n'.join(sorted(item['exposures'])), 'diseases': '\n'.join(sorted(item['diseases'])),
            'prior_displayed_context_count': item['prior_displayed_context_count'],
            'prior_poolable_context_count': item['prior_poolable_context_count'],
            'prior_classifications': _cell(dict(item['prior_classifications'])),
            'availability_scope': 'official_PubMed_to_PMC_lookup', 'source_availability': 'verified_no_PMC_article',
            'skip_reason': UNAVAILABLE_REASON, 'policy_exclusion_code': SKIP_CODE,
            'source_receipts_json': _cell(article_proofs[pmid]['source_receipts']),
            'review_status': 'skipped_source_policy_audit', 'eligibility_review_blocking': False,
            'human_review_decision': '', 'human_review_notes': '',
        })
    skipped_table = _table(list(skipped_rows[0]), skipped_rows, binding, 'skipped_articles_csv_intermediate')
    artifacts = {}
    for name, value in (('publication_projection.json', projection),
                        ('discrepancy_rows.json', discrepancies),
                        ('skipped_article_rows.json', skipped_table)):
        artifacts[name] = _immutable_json(generation/name, value)
    manifest = {'schema_version': 1, 'kind': 'source_availability_policy_generation',
                'policy_version': POLICY_VERSION, 'campaign': run.name,
                'policy_id': POLICY_VERSION, 'user_instruction': USER_INSTRUCTION,
                'generation': str(generation.relative_to(run)), 'source_reconciliation': binding,
                'source_packet_digest': metadata.get('packet_digest'),
                'original_source_unchanged': True, 'policy_scope': 'article',
                'summary': summary, 'artifacts': artifacts,
                'csv_authored': False, 'additional_model_calls': 0}
    manifest['receipt_digest'] = digest_json(manifest)
    _immutable_json(existing_manifest, manifest)
    return manifest
