#!/usr/bin/env python3
"""Build sealed opt-in summaries from temporary trusted native cache copies.

Examples:
  python scripts/build_preprint_summaries.py --cache-root combined --plot-root Plot --include-subexposures yes --languages en
  python scripts/build_preprint_summaries.py --cache-root combined --plot-root Plot --include-subexposures yes --keep-latest-cohort --languages en

All source caches and default outputs are read-only. No retrieval or models run.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import importlib
import json
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from preprint_ui import (PreprintViewError, applicable_preprint_contexts,
    compose_preprint_view, preprint_manifest_stamp, preprint_status, preprint_variant_root,
    write_preprint_summary_seal, record_identity, normalize_preprint_frame)


def _sha(path):
    return sha256(path.read_bytes()).hexdigest()


def _json_rows(rows):
    """Persist native final rows without nonfinite/pandas JSON sentinels."""
    def clean(value):
        if isinstance(value, dict):
            return {str(key): clean(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(item) for item in value]
        if isinstance(value, float):
            import math
            return value if math.isfinite(value) else None
        if hasattr(value, 'item'):
            return clean(value.item())
        return value
    return json.loads(json.dumps(clean(rows), default=str, allow_nan=False))


@contextmanager
def capture_native_pooling(module, mode, source_variant, source_root, staged_root, audits, receipts):
    """Capture the native final gate, without repeating or changing selection."""
    import meta_analysis
    from functools import wraps
    original_perform = meta_analysis.perform_meta_analysis
    original_select = meta_analysis.select_cohort_pooling_frame
    original_capture = meta_analysis.capture_pooling_rows
    current_call, current_cell = [], []

    def selected(frame, *args, **kwargs):
        if current_call:
            current_call[-1]['evaluated_rows'] = frame.to_dict('records')
        return original_select(frame, *args, **kwargs)

    def captured(frame):
        if current_call:
            current_call[-1]['selected_rows'] = frame.to_dict('records')
        return original_capture(frame)

    @wraps(original_perform)
    def perform(frame, disease, exposure, *args, **kwargs):
        cell = dict(current_cell[-1] if current_cell else {})
        fields = cell.pop('introduced_metadata_fields', [])
        frame = normalize_preprint_frame(frame, fields)
        if kwargs.get('df_all') is not None:
            kwargs['df_all'] = normalize_preprint_frame(kwargs['df_all'], fields)
        input_rows = frame.to_dict('records')
        call = dict(cell, source_repo=ROOT.name, disease=disease, exposure=exposure,
                    outcome=kwargs.get('outcome', 'Incidence'), include_subexposures=mode,
                    source_variant=source_variant, evaluated_rows=[], selected_rows=[])
        current_call.append(call)
        try:
            result = original_perform(frame, disease, exposure, *args, **kwargs)
        finally:
            current_call.pop()
        if call.get('affected') or any(row.get('preprint_derived') for row in input_rows):
            call.pop('affected', None)
            evaluated = call.pop('evaluated_rows')
            call['evaluated_record_ids'] = [record_identity(row) for row in evaluated]
            call['selected_rows'] = _json_rows(call['selected_rows'])
            call['selected_record_ids'] = [record_identity(row) for row in call['selected_rows']]
            call['pooled_n'] = len(call['selected_rows']) if isinstance(result, dict) and result.get('headline') and not result.get('error') else 0
            call['headline'] = _json_rows((result.get('headline') or {}) if isinstance(result, dict) else {})
            call['selection_policy'] = 'native_final_pooling_gate'
            call['preprint_manifest_sha256'] = preprint_manifest_stamp(ROOT)
            call['selected_rows_sha256'] = sha256(json.dumps(call['selected_rows'], sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            receipts.append(call)
        return result

    original_summary = getattr(module, 'summarize_cache', None)
    femina = None
    if original_summary:
        @wraps(original_summary)
        def summarize(path, disease, exposure, dietary, *args, **kwargs):
            relative = str((Path(source_root)/Path(path).relative_to(staged_root)).relative_to(ROOT))
            cell = dict(source_cache_paths=[relative], dataset='dietary' if dietary else 'combined', affected=relative in audits,
                        introduced_metadata_fields=sorted({field for audit in audits.get(relative, [])
                            for field in audit.get('introduced_metadata_fields', [])}))
            current_cell.append(cell)
            start = len(receipts)
            try:
                result = original_summary(path, disease, exposure, dietary, *args, **kwargs)
            except Exception as exc:
                receipts.append(dict(source_cache_paths=[relative], dataset=cell['dataset'],
                    disease=disease, exposure=exposure, native_error=str(exc)))
                raise
            finally:
                current_cell.pop()
            if cell['affected'] and len(receipts) == start:
                receipts.append(dict(source_repo=ROOT.name, disease=disease, exposure=exposure,
                    outcome='Incidence', include_subexposures=mode, source_variant=source_variant,
                    source_cache_paths=[relative], dataset=cell['dataset'], evaluated_record_ids=[],
                    selected_record_ids=[], selected_rows=[], pooled_n=0,
                    selection_policy='native_prepooling_eligibility_returned_no_estimate',
                    preprint_manifest_sha256=preprint_manifest_stamp(ROOT)))
            if isinstance(result, dict) and any(row.get('preprint_derived') is True
                    for receipt in receipts[start:] for row in receipt.get('selected_rows', [])):
                result['preprint_derived'] = True
            return result
        module.summarize_cache = summarize
    elif ROOT.name == 'metaFemina':
        femina = importlib.import_module('scripts.summary_analysis')
        original_summary = femina.analyze_saved
        @wraps(original_summary)
        def analyze(studies, cancer, exposure, measurement=None, subcategory=None):
            context_ids = {row.get('preprint_context_id') for row in studies if row.get('preprint_derived')}
            paths = sorted({relative for relative, items in audits.items() if any(
                context_id in audit.get('applied_contexts', []) for audit in items for context_id in context_ids)})
            cell = dict(source_cache_paths=paths, dataset='dietary' if measurement == 'dietary_intake' else 'combined',
                        subcategory=subcategory, affected=bool(paths),
                        introduced_metadata_fields=sorted({field for path in paths for audit in audits.get(path, [])
                            for field in audit.get('introduced_metadata_fields', [])}))
            current_cell.append(cell)
            try:
                return original_summary(studies, cancer, exposure, measurement=measurement, subcategory=subcategory)
            except Exception as exc:
                receipts.append(dict(source_cache_paths=paths, dataset=cell['dataset'],
                    disease=cancer, exposure=exposure, native_error=str(exc)))
                raise
            finally:
                current_cell.pop()
        femina.analyze_saved = analyze
    meta_analysis.perform_meta_analysis = perform
    meta_analysis.select_cohort_pooling_frame = selected
    meta_analysis.capture_pooling_rows = captured
    try:
        yield
    finally:
        meta_analysis.perform_meta_analysis = original_perform
        meta_analysis.select_cohort_pooling_frame = original_select
        meta_analysis.capture_pooling_rows = original_capture
        if femina:
            femina.analyze_saved = original_summary
        elif original_summary:
            module.summarize_cache = original_summary


@contextmanager
def navy_native_exposure_labels(module):
    """Mark summary exposure labels only from captured selected-source flags."""
    from functools import wraps
    import inspect
    from matplotlib.axes import Axes
    originals = {}
    for name in ('forest_plot', 'heterogeneity_plot'):
        original = getattr(module, name, None)
        if not original:
            continue
        originals[name] = original
        def wrapper(function):
            @wraps(function)
            def render(*args, **kwargs):
                bound = inspect.signature(function).bind_partial(*args, **kwargs).arguments
                labels = {module.exposure_label(ROOT, row['Exposure'], bound.get('locale', 'en'))
                          for row in bound.get('rows', []) if row.get('preprint_derived') is True}
                if not labels:
                    return function(*args, **kwargs)
                text, annotate = Axes.text, Axes.annotate
                def source_text(axis, x, y, value, *positional, **options):
                    if isinstance(value, str) and value in labels:
                        options['color'] = '#000080'
                    return text(axis, x, y, value, *positional, **options)
                def source_annotation(axis, value, *positional, **options):
                    if isinstance(value, str) and value in labels:
                        options['color'] = '#000080'
                    return annotate(axis, value, *positional, **options)
                Axes.text, Axes.annotate = source_text, source_annotation
                try:
                    return function(*args, **kwargs)
                finally:
                    Axes.text, Axes.annotate = text, annotate
            return render
        setattr(module, name, wrapper(original))
    try:
        yield
    finally:
        for name, original in originals.items():
            setattr(module, name, original)


@contextmanager
def _plot_source_label():
    from matplotlib.figure import Figure
    original = Figure.savefig
    def savefig(figure, *args, **kwargs):
        label = figure.text(.01, 1.015, 'Reviewed preprint recoveries included · preprints are not peer reviewed',
                            ha='left', va='bottom', fontsize=8, color='#000080')
        try:
            kwargs['bbox_inches'] = 'tight'
            return original(figure, *args, **kwargs)
        finally:
            label.remove()
    Figure.savefig = savefig
    try:
        yield
    finally:
        Figure.savefig = original


def materialize_cache(source_root, staged_root, mode, source_variant):
    """Copy only native evidence/configs, replacing rows in exact bound files."""
    source_root = Path(source_root).resolve()
    if not source_root.is_relative_to(ROOT):
        raise PreprintViewError('The source cache must be inside this repository.')
    shutil.copytree(source_root, staged_root, ignore=shutil.ignore_patterns('Plot', 'static', '__pycache__'))
    selectors = dict(source_repo=ROOT.name, include_subexposures=mode, source_variant=source_variant)
    contexts = applicable_preprint_contexts(ROOT, selectors, source_root=source_root)
    paths = {}
    for context in contexts:
        for relative in context.get('source_cache_paths') or context.get('baseline_files') or {}:
            original = (ROOT / relative).resolve()
            if original.is_relative_to(source_root):
                paths.setdefault(relative, []).append(context)
    audits = {}
    for relative, matches in paths.items():
        original = ROOT / relative
        target = Path(staged_root) / original.relative_to(source_root)
        if original.is_file():
            payload = json.loads(original.read_text())
        else:
            payload = matches[0].get('native_payload')
            if not isinstance(payload, dict):
                raise PreprintViewError('A new native cache requires a reviewed complete native_payload.')
        if not isinstance(payload, dict) or not isinstance(payload.get('studies'), list):
            continue
        rows = payload['studies']
        per_file = []
        seen = set()
        for item in matches:
            selector = item['selector']
            key = json.dumps(selector, sort_keys=True)
            if key in seen:
                continue
            seen.add(key)
            rows, audit = compose_preprint_view(rows, ROOT, True,
                {**selector, '_cache_path': relative}, allow_additions=True)
            per_file.append(audit)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({**payload, 'studies': rows}, ensure_ascii=False, indent=2)+'\n')
        audits[relative] = per_file
    if contexts and not audits:
        raise PreprintViewError('Accepted recovery contexts do not map to this native cache root.')
    return audits


def _label_workbooks(output, native_pooling=()):
    from openpyxl import load_workbook
    from openpyxl.styles import Font
    from copy import copy
    ownership = {}
    manifest_path = output/'summary_manifest.json'
    if manifest_path.is_file():
        for scope in json.loads(manifest_path.read_text()).get('scopes', {}).values():
            for dataset, item in scope.get('workbooks', {}).items():
                ownership[item.get('filename')] = (scope.get('label'), dataset, None)
    manifest_path = output/'workbook_manifest.json'
    if manifest_path.is_file():
        for key, item in json.loads(manifest_path.read_text()).items():
            profile = item.get('analysis_profile') or {}
            ownership[item.get('filename')] = (profile.get('disease'), key.rsplit('/', 1)[-1], profile.get('subcategory'))
    for path in output.rglob('*.xlsx'):
        book = load_workbook(path)
        disease, dataset, subcategory = ownership.get(path.name, (None, None, None))
        preprint_exposures = {cell['exposure'] for cell in native_pooling
            if cell.get('disease') == disease and cell.get('dataset') == dataset
            and cell.get('subcategory') == subcategory and cell.get('pooled_n', 0) > 0
            and any(row.get('preprint_derived') is True for row in cell.get('selected_rows', []))}
        for data_sheet in book.worksheets:
            header = [cell.value for cell in data_sheet[1]]
            if 'Exposure' in header:
                column = header.index('Exposure')
                for row in data_sheet.iter_rows(min_row=2):
                    if row[column].value in preprint_exposures:
                        font = copy(row[column].font)
                        font.color = '000080'
                        row[column].font = font
        if 'Evidence source' in book.sheetnames:
            del book['Evidence source']
        sheet = book.create_sheet('Evidence source')
        for row in [('Setting', 'Value'), ('Include recovered preprint evidence', 'Yes'),
                    ('Source status', 'Preprint-derived recoveries; preprints are not peer reviewed'),
                    ('Article identity', 'Original journal PMID and publication date retained; one source view per context'),
                    ('Recovery manifest SHA-256', preprint_manifest_stamp(ROOT))]:
            sheet.append(row)
        sheet.column_dimensions['A'].width = 45
        sheet.column_dimensions['B'].width = 100
        sheet.freeze_panes = 'A2'
        for row in sheet:
            for cell in row:
                cell.font = Font(color='000080', bold=cell.row == 1)
        book.save(path)
        book.close()


def complete_native_cell_receipts(receipts, mode, source_variant, audits):
    """A source context omitted by the native generator has no saved estimate."""
    for context in applicable_preprint_contexts(ROOT, dict(source_repo=ROOT.name,
            include_subexposures=mode, source_variant=source_variant)):
        selector = context['selector']
        paths = sorted(set(context.get('source_cache_paths') or context.get('baseline_files') or {}).intersection(audits))
        if not paths:
            continue
        for dataset in ('combined', 'dietary'):
            if any(cell.get('source_repo') == ROOT.name and cell.get('include_subexposures') == mode
                   and cell.get('source_variant') == source_variant and cell['dataset'] == dataset
                   and set(cell.get('source_cache_paths') or []).intersection(paths)
                   for cell in receipts):
                continue
            receipts.append(dict(source_repo=ROOT.name, disease=selector['disease'], exposure=selector['exposure'],
                outcome=selector['outcome'], include_subexposures=mode, source_variant=source_variant,
                dataset=dataset, source_cache_paths=paths, evaluated_record_ids=[], selected_record_ids=[],
                selected_rows=[], pooled_n=0, headline={},
                selected_rows_sha256=sha256(b'[]').hexdigest(),
                selection_policy='native_generator_produced_no_estimate_for_recovered_source_context',
                preprint_manifest_sha256=preprint_manifest_stamp(ROOT)))
    for cell in receipts:
        paths = cell.get('source_cache_paths') or []
        native_ids = {Path(path).parent.name for path in paths}
        labels = {context['selector']['exposure'] for context in applicable_preprint_contexts(ROOT,
            dict(source_repo=ROOT.name, include_subexposures=mode, source_variant=source_variant))
            if set(context.get('source_cache_paths') or []).intersection(paths)}
        if len(native_ids) == 1:
            cell['native_exposure_id'] = next(iter(native_ids))
        if len(labels) == 1:
            cell['exposure_label'] = next(iter(labels))


def _seal(namespace):
    script = ROOT/'scripts/build_preprint_summaries.py'
    codes = {'scripts/build_preprint_summaries.py': _sha(script)} if script.is_file() else {}
    return write_preprint_summary_seal(namespace, ROOT, producing_code=codes)


def build(cache_root, plot_root, mode='yes', source_variant='combined', keep_latest_cohort=False, languages=('en',)):
    cache_root, plot_root = Path(cache_root).resolve(), Path(plot_root).resolve()
    if not preprint_status(ROOT)['available']:
        raise PreprintViewError('A complete reviewed recovery release is required.')
    applicable = applicable_preprint_contexts(ROOT, dict(source_repo=ROOT.name,
        include_subexposures=mode, source_variant=source_variant), source_root=cache_root)
    if not applicable:
        return dict(schema_version=1, include_preprints=True, reused_base=True,
                    reason='The complete released dataset has no applicable recovered context.',
                    preprint_manifest_sha256=preprint_manifest_stamp(ROOT), generated_files=[])
    if not plot_root.is_relative_to(ROOT):
        raise PreprintViewError('Published opt-in output must be inside this repository.')
    before = {str(path.relative_to(ROOT)): _sha(path) for path in cache_root.rglob('*')
              if path.is_file() and not {'Plot','static','__pycache__'}.intersection(path.relative_to(cache_root).parts)}
    namespace = preprint_variant_root(plot_root, True)
    namespace.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='preprint-summary-input-') as scratch, \
         tempfile.TemporaryDirectory(prefix='.preprint-summary-stage-', dir=namespace.parent) as staging:
        staged_cache, produced = Path(scratch)/'cache', Path(staging)/'produced'
        audits = materialize_cache(cache_root, staged_cache, mode, source_variant)
        native_pooling = []
        with _plot_source_label():
            if ROOT.name == 'metaFemina':
                module = importlib.import_module('scripts.build_subexposure_outputs')
                with capture_native_pooling(module, mode, source_variant, cache_root, staged_cache, audits, native_pooling):
                    module.build_summaries(staged_cache, mode, keep_latest_cohort=keep_latest_cohort)
                produced = staged_cache/'Plot'/('cohort_latest' if keep_latest_cohort else '')
            else:
                module = importlib.import_module('scripts.build_summary_plots')
                with capture_native_pooling(module, mode, source_variant, cache_root, staged_cache, audits, native_pooling), navy_native_exposure_labels(module):
                    module.build(staged_cache, produced, tuple(languages), keep_latest_cohort=keep_latest_cohort)
        errors = [cell for cell in native_pooling if cell.get('native_error')]
        if errors:
            raise PreprintViewError('The native summary generator reported an error; no opt-in output was promoted: '+json.dumps(errors))
        complete_native_cell_receipts(native_pooling, mode, source_variant, audits)
        _label_workbooks(produced, native_pooling)
        for path in produced.rglob('*manifest.json'):
            data = json.loads(path.read_text())
            if isinstance(data, dict):
                data.update(include_preprints=True, preprint_manifest_sha256=preprint_manifest_stamp(ROOT))
                path.write_text(json.dumps(data, ensure_ascii=False, indent=2)+'\n')
        after = {str(path.relative_to(ROOT)): _sha(path) for path in cache_root.rglob('*')
                 if path.is_file() and not {'Plot','static','__pycache__'}.intersection(path.relative_to(cache_root).parts)}
        if before != after:
            raise PreprintViewError('Default source files changed during summary generation.')
        receipt = dict(schema_version=1, generated_at=datetime.now(timezone.utc).isoformat(),
            include_preprints=True, keep_latest_cohort=bool(keep_latest_cohort), include_subexposures=mode,
            source_variant=source_variant, preprint_manifest_sha256=preprint_manifest_stamp(ROOT),
            default_source_files_unchanged=True, source_files=before, selection_audits=audits,
            native_pooling_cells=native_pooling,
            generated_files=sorted(str(path.relative_to(produced)) for path in produced.rglob('*') if path.is_file()))
        (produced/'preprint_build_receipt.json').write_text(json.dumps(receipt, indent=2)+'\n')
        assembled = Path(staging)/'preprints_included'
        if namespace.is_dir():
            shutil.copytree(namespace, assembled)
        else:
            assembled.mkdir()
        target = assembled/'cohort_latest' if keep_latest_cohort else assembled
        if keep_latest_cohort:
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(produced, target)
        else:
            for path in list(assembled.iterdir()):
                if path.name == 'cohort_latest':
                    continue
                shutil.rmtree(path) if path.is_dir() else path.unlink()
            shutil.copytree(produced, assembled, dirs_exist_ok=True)
        _seal(assembled)
        backup = namespace.parent/(namespace.name+'.preprint-previous')
        if backup.exists():
            raise PreprintViewError('An earlier summary promotion needs inspection before retrying.')
        if namespace.exists():
            namespace.replace(backup)
        try:
            assembled.replace(namespace)
        except BaseException:
            if backup.exists():
                backup.replace(namespace)
            raise
        if backup.exists():
            archive = Path(tempfile.mkdtemp(prefix='preprint-summary-previous-'))/'namespace'
            shutil.move(str(backup), archive)
            receipt['previous_optional_output_archive'] = str(archive)
        return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cache-root', type=Path, required=True)
    parser.add_argument('--plot-root', type=Path, required=True)
    parser.add_argument('--include-subexposures', choices=['yes','no'], required=True)
    parser.add_argument('--source-variant', choices=['combined','chatgpt'], default='combined')
    parser.add_argument('--keep-latest-cohort', action='store_true')
    parser.add_argument('--languages', nargs='+', default=['en'])
    args = parser.parse_args()
    receipt = build(args.cache_root, args.plot_root, args.include_subexposures,
                    args.source_variant, args.keep_latest_cohort, args.languages)
    print(json.dumps(receipt, indent=2))


if __name__ == '__main__':
    main()
