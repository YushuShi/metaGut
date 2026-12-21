#!/usr/bin/env python3
"""Rebuild one published summary variant from its already adjudicated R3 caches.

Build default IBD views first, then refresh policy_manifest.json before latest.
For provisional_ui refresh active preprint bindings first. Run --preprints
twice per mode in sequence (shared release seal). No model or retrieval calls.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault('MPLCONFIGDIR', str(Path(tempfile.gettempdir()) / 'metagut-r3-mpl'))
from scripts import build_summary_plots as plots, plot_localization as labels
from scripts.build_ibd_latest_cohort import annotate_ibd_status, digest
from ibd_cohort_summary import cohort_binding, seal_latest_summary, source_binding

LANGUAGES = ('en', 'zh-CN', 'es', 'fr')


def read(path):
    return json.loads(path.read_text()) if path.is_file() else {}


def write(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + '\n')


def localize():
    # The web catalog includes additional disease scopes and exposures whose
    # previous summaries contained no eligible rows.
    for text, translations in read(ROOT/'static/i18n-translations.json').items():
        if not isinstance(translations, dict):
            continue
        if all(translations.get(k) for k in LANGUAGES[1:]):
            labels.GUT_EXPOSURE_LABELS.setdefault(labels.normalize_key(text), translations)
            labels.DISEASE_LABELS.setdefault(text, translations)
    for name, zh, es, fr in [
        ('l_lysine', 'L-赖氨酸', 'L-lisina', 'L-lysine'),
        ('inositol', '肌醇', 'Inositol', 'Inositol'),
    ]:
        labels.GUT_EXPOSURE_LABELS.setdefault(name, dict(zip(LANGUAGES[1:], (zh, es, fr))))


def hashes(folder, relative):
    return {str(p.relative_to(relative)): digest(p)
            for p in sorted(folder.rglob('*')) if p.is_file()}


def check_assets(stage, manifest):
    if not manifest.get('scopes') or set(manifest['languages']) != set(LANGUAGES):
        raise ValueError('Incomplete summary scope or locale inventory')
    for slug, scope in manifest['scopes'].items():
        if slug != plots.safe_component(scope['label']):
            raise ValueError(f'Invalid scope key {slug}')
        for entry in scope['workbooks'].values():
            if not (stage/entry['filename']).stat().st_size:
                raise ValueError('Empty workbook')
        for entry in scope['plots'].values():
            if not entry['available']:
                continue
            if set(entry['locales']) != set(LANGUAGES):
                raise ValueError(f'Missing translations: {entry["filename"]}')
            for name in entry['locales'].values():
                if not (stage/name).stat().st_size:
                    raise ValueError('Empty figure')


def publish(stage, target):
    # Default, latest, and opt-in variants can coexist. Never replace a
    # sibling namespace or unrelated assets. Remove only obsolete summary files.
    target.mkdir(parents=True, exist_ok=True)
    files = {p.relative_to(stage) for p in stage.rglob('*') if p.is_file()}
    patterns = ('forest_*.pdf', 'plot_*_vs_heterogeneity_*.pdf',
                'plot_*_vs_heterogeneity_*.png', 'exposures_meta_analysis_*.xlsx')
    for pattern in patterns:
        for prefix in ('', 'locales/*/'):
            for path in target.glob(prefix+pattern):
                if path.relative_to(target) not in files:
                    path.unlink()
    last = ['summary_manifest.json', 'cohort_latest_build_receipt.json', 'cohort_latest_release.json']
    for name in sorted(files, key=lambda p: 1+last.index(str(p)) if str(p) in last else 0):
        out = target/name
        out.parent.mkdir(parents=True, exist_ok=True)
        os.replace(stage/name, out)


def generate(base, mode, latest, stage, *, repo=ROOT):
    variant = base/'subexposure_views'/mode
    cache = variant/'Cached_results'
    target = variant/'Plot'/('cohort_latest' if latest else '')
    previous = read(target/'summary_manifest.json')
    policy = read(base/'policy_manifest.json')
    interim = read(base/'interim_manifest.json')
    coverage = interim.get('screening_coverage')
    if read(cache/'_subexposure_manifest.json').get('include_subexposures') not in (None, mode):
        raise ValueError('Cache mode mismatch')
    inputs = hashes(cache, repo)
    if not inputs:
        raise ValueError(f'No cache files under {cache}')
    identity = cohort_binding(ROOT) if latest else None
    view = dict(root=str(base), kind='policy', manifest=policy)
    ibd_source = source_binding(view, mode, verify_files=True) if latest and policy else None
    localize()
    built = plots.build(cache, stage, LANGUAGES, strict=True, screening_coverage=coverage,
                        keep_latest_cohort=latest)
    if not previous.get('scopes', {}).keys() <= built['scopes'].keys():
        raise ValueError('A previously published disease is absent from the updated cache inventory')
    # Retain source policy labels only. Recompute all counts, files and hashes.
    for key in ('canonical_track', 'nonpoolable_status_policy', 'both_nonpoolable_display_policy',
                'minimum_cases', 'manual_review_pending', 'pair_nonpoolable_display_policy',
                'human_endpoint_decision_version', 'trend_ci_guard_version',
                'multicancer_revision_version', 'provisional_ui_version'):
        if key in previous:
            built[key] = previous[key]
    built['include_subexposures'] = mode
    built['forest_presentation'] = {
        'version': 'separate-prediction-interval-2026-09-27',
        'prediction_interval': 'Saved finite positive ordered bounds; dashed line below CI with end caps'}
    write(stage/'summary_manifest.json', built)
    check_assets(stage, built)
    if hashes(cache, repo) != inputs:
        raise ValueError('The source caches changed during rendering')
    if latest:
        if cohort_binding(ROOT) != identity:
            raise ValueError('The cohort bindings changed during rendering')
        if policy:
            annotate_ibd_status(stage, built, mode, policy['policy_id'])
            seal_latest_summary(view, mode, ROOT, stage, ibd_source, identity)
        artifacts = hashes(stage, stage)
        artifacts.pop('cohort_latest_release.json', None)
        campaign = policy.get('campaign') or interim.get('campaign') or 'cancer'
        write(stage/'cohort_latest_build_receipt.json', dict(
            generated_at=datetime.now(timezone.utc).isoformat(), repository='metaGut',
            mode=mode, campaign=campaign, languages=list(LANGUAGES), source_sha256=inputs,
            identity_sha256={name: digest(ROOT/name) for name in
                             ('data/cohort_registry.json', 'data/cohort_record_metadata.json', 'cohort_identity.py')},
            artifact_sha256=artifacts, input_files_unchanged=True))
        if policy:
            seal_latest_summary(view, mode, ROOT, stage, ibd_source, identity)
    return built


def preprints(variant, mode, latest):
    from scripts import build_preprint_summaries as opt
    from preprint_ui import verify_preprint_summary_asset

    class SourceRoot(type(ROOT)):
        # The native builder reads the repository identifier via ROOT.name.
        # Worktree folder names need not match that identifier.
        @property
        def name(self):
            return 'metaGut' if self == ROOT else super().name

    localize()
    opt.ROOT = SourceRoot(ROOT)
    receipt = opt.build(variant/'Cached_results', variant/'Plot', mode,
                        keep_latest_cohort=latest, languages=LANGUAGES)
    if receipt.get('reused_base'):
        raise ValueError('Expected reviewed preprint records in this namespace')
    target = variant/'Plot/preprints_included'/('cohort_latest' if latest else '')
    path = target/'summary_manifest.json'
    if not verify_preprint_summary_asset(path, ROOT):
        raise ValueError('Invalid preprint seal')
    manifest = read(path)
    check_assets(target, manifest)
    return manifest



def refresh_preprint_bindings():
    """Rebind the same reviewed journal records, without changing the opt-in evidence."""
    from preprint_ui import (_validate_article_gate, compose_preprint_view,
                             preprint_manifest_path, preprint_status, record_identity)
    path = preprint_manifest_path(ROOT)
    original = path.read_bytes()
    packet = json.loads(original)
    if packet.get('repository') != 'metaGut' or packet.get('status') != 'complete':
        raise ValueError('A complete metaGut preprint manifest is required')
    changes = {}
    checks = []
    for context in packet['contexts']:
        if context['review']['decision'] != 'include':
            continue
        _validate_article_gate(context, ROOT)
        originals = set(context['original_record_ids'])
        if context['operation'] != 'replace' or not originals:
            raise ValueError('Expected a reviewed replacement')
        pmid = str(context['publication_anchor']['pmid'])
        selector = context['selector']
        if selector.get('source_repo') != 'metaGut':
            raise ValueError('Unexpected preprint source repository')
        bindings = context['baseline_files']
        for name in context['source_cache_paths']:
            if name not in bindings or not name.startswith('combined/provisional_ui/subexposure_views/'):
                raise ValueError(f'Unbound journal cache {name}')
            cache = read(ROOT/name)
            rows = [r for r in cache['studies'] if str(r.get('PMID')) == pmid]
            if ({record_identity(r) for r in rows} != originals or len(rows) != len(originals)
                    or any(r.get('preprint_derived') for r in rows)
                    or cache['disease'] != selector['disease'] or cache['exposure'] != selector['exposure']):
                raise ValueError(f'Journal replacement identity changed for {pmid} in {name}')
            checks.append((name, context))
        for name, expected in bindings.items():
            file = (ROOT/name).resolve()
            if not file.is_relative_to(ROOT) or not file.is_file():
                raise ValueError(f'Missing source binding {name}')
            current = digest(file)
            if current != expected:
                if name not in context['source_cache_paths'] and file.suffix != '.py':
                    raise ValueError(f'Unexpected preprint input change: {name}')
                changes[name] = {'previous': expected, 'current': current}
                bindings[name] = current
    if changes:
        packet['r3_rebinding'] = {'bindings': changes, 'prior_manifest_sha256': digest(path)}
    with tempfile.TemporaryDirectory(dir=ROOT) as temp:
        staged = Path(temp)/path.name
        if changes:
            write(staged, packet)
            if path.read_bytes() != original:
                raise ValueError('The preprint manifest changed during validation')
            os.replace(staged, path)
        try:
            status = preprint_status(ROOT)
            for name, context in checks:
                _, audit = compose_preprint_view(read(ROOT/name)['studies'], ROOT, True,
                    {**context['selector'], '_cache_path': name}, allow_additions=True)
                if context['context_id'] not in audit['applied_contexts']:
                    raise ValueError(f'Reviewed replacement did not apply in {name}')
        except BaseException:
            if changes:
                staged.write_bytes(original)
                os.replace(staged, path)
            raise
    print(json.dumps(dict(changed_files=sorted(changes), checked_caches=len(checks), status=status)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', type=Path)
    parser.add_argument('--mode', choices=('yes', 'no'))
    parser.add_argument('--latest', choices=('yes', 'no'))
    parser.add_argument('--preprints', action='store_true')
    parser.add_argument('--refresh-preprint-bindings', action='store_true')
    args = parser.parse_args()
    if args.refresh_preprint_bindings:
        if args.base or args.mode or args.latest or args.preprints:
            parser.error('Refresh preprint bindings as a separate step')
        return refresh_preprint_bindings()
    if not (args.base and args.mode and args.latest):
        parser.error('Specify --base, --mode and --latest')
    base = (ROOT/args.base).resolve()
    if not base.is_relative_to(ROOT/'combined'):
        parser.error('Expected a release base under combined/')
    latest = args.latest == 'yes'
    variant = base/'subexposure_views'/args.mode
    if not (variant/'Cached_results').is_dir():
        parser.error('Missing source cache')
    start = time.monotonic()
    if args.preprints:
        if base != ROOT/'combined/provisional_ui':
            parser.error('Only provisional_ui has an opt-in preprint release')
        result = preprints(variant, args.mode, latest)
    else:
        if latest and base == ROOT/'combined':
            print('Skipped combined, which has no latest-cohort release')
            return
        target = variant/'Plot'/('cohort_latest' if latest else '')
        with tempfile.TemporaryDirectory(dir=ROOT, prefix='.r3-summary-') as folder:
            stage = Path(folder)
            result = generate(base, args.mode, latest, stage)
            publish(stage, target)
    print(json.dumps(dict(base=str(base.relative_to(ROOT)), mode=args.mode, latest=latest,
                          preprints=args.preprints, scopes=len(result['scopes']),
                          seconds=round(time.monotonic()-start, 2))))


if __name__ == '__main__':
    main()
