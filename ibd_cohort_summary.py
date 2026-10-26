"""Integrity for latest-cohort summaries added to a completed IBD policy view.

The original policy manifest and all default results remain immutable. This
separate seal binds derived summaries to that policy and the cohort metadata.
"""
from pathlib import Path
import hashlib
import json

from cohort_summary_support import bind_cohort_manifest, cohort_manifest_current

CAMPAIGN = 'ibd_extension_2026-10-24'
SEAL = 'cohort_latest_release.json'


def sha256(path):
    with Path(path).open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def cohort_binding(repo_root):
    result = bind_cohort_manifest({}, repo_root)
    for field in ('cohort_registry_sha256','cohort_record_metadata_sha256','cohort_policy_sha256'):
        if not isinstance(result.get(field),str) or len(result[field]) != 64:
            raise ValueError('Cohort registry, record metadata and selection code must be present.')
    return result


def latest_root(view, mode):
    if mode not in {'yes','no'}:
        raise ValueError('Subexposure mode must be yes or no.')
    return Path(view['root'])/'subexposure_views'/mode/'Plot/cohort_latest'


def source_binding(view, mode, verify_files=False):
    if mode not in {'yes','no'}:
        raise ValueError('Subexposure mode must be yes or no.')
    root = Path(view['root']).resolve()
    manifest_path = root/'policy_manifest.json'
    manifest = view.get('manifest') or {}
    if (not isinstance(manifest,dict) or view.get('kind') != 'policy' or manifest.get('campaign') != CAMPAIGN
            or manifest.get('publication_status') != 'complete'
            or manifest_path.is_symlink() or not manifest_path.is_file()
            or json.loads(manifest_path.read_text()) != manifest):
        raise ValueError('Latest IBD summaries require the pinned completed policy view.')
    prefix = f'subexposure_views/{mode}/Cached_results/'
    files = {name:value for name,value in manifest['files'].items()
             if name.startswith(prefix) and name.endswith('.json')}
    if not files:
        raise ValueError('The requested policy cache mode is absent; fallback is forbidden.')
    if verify_files:
        actual = {str(path.relative_to(root)) for path in (root/prefix).rglob('*.json') if path.is_file()}
        if actual != set(files):
            raise ValueError('The policy cache inventory changed.')
        for relative,expected in files.items():
            path=root/relative
            if path.is_symlink() or not path.resolve().is_relative_to(root) or sha256(path) != expected:
                raise ValueError('A policy source cache is missing or changed: '+relative)
    return {'campaign':CAMPAIGN,'policy_id':manifest['policy_id'],
            'view_path':manifest['view_path'],'policy_manifest_sha256':sha256(manifest_path),
            'source_files':files,'include_subexposures':mode}


def seal_latest_summary(view, mode, repo_root, output, expected_source=None, expected_cohort=None):
    """Seal a completed staging tree; no original policy files are written."""
    output=Path(output)
    source=source_binding(view,mode,verify_files=True)
    binding=cohort_binding(repo_root)
    if expected_source is not None and source != expected_source:
        raise ValueError('The IBD source policy changed during generation.')
    if expected_cohort is not None and binding != expected_cohort:
        raise ValueError('Cohort metadata changed during generation.')
    path=output/'summary_manifest.json';manifest=json.loads(path.read_text())
    if not cohort_manifest_current(manifest,repo_root):
        raise ValueError('The generated summary has stale cohort provenance.')
    manifest['ibd_source_policy']={key:value for key,value in source.items() if key!='source_files'}
    path.write_text(json.dumps(manifest,indent=2)+'\n')
    files={str(p.relative_to(output)):sha256(p) for p in sorted(output.rglob('*'))
           if p.is_file() and p.name!=SEAL}
    seal={'schema_version':1,'kind':'ibd_latest_cohort_summary',**binding,**source,'files':files}
    (output/SEAL).write_text(json.dumps(seal,indent=2)+'\n')
    return seal


def verify_latest_summary_asset(view, mode, repo_root, path, allow_missing=False):
    """Verify a latest manifest/download against its separate source-bound seal."""
    path=Path(path);root=latest_root(view,mode)
    if not path.resolve().is_relative_to(root.resolve()) or path.is_symlink():
        raise ValueError('Latest IBD summary path escapes the selected mode.')
    seal_path=root/SEAL
    if not seal_path.exists() and allow_missing and not path.exists():
        return False
    if seal_path.is_symlink():
        raise ValueError('Latest summary seal must be a regular file.')
    seal=json.loads(seal_path.read_text())
    if not isinstance(seal,dict) or not isinstance(seal.get('files'),dict):
        raise ValueError('Invalid latest IBD summary seal shape.')
    source=source_binding(view,mode)
    if (seal.get('schema_version')!=1 or seal.get('kind')!='ibd_latest_cohort_summary'
            or any(seal.get(key)!=value for key,value in source.items())
            or not cohort_manifest_current(seal,repo_root)):
        raise ValueError('Latest IBD summary source/cohort binding is stale.')
    manifest_path=root/'summary_manifest.json'
    for target in {path,manifest_path}:
        relative=str(target.relative_to(root))
        if target.is_symlink() or not target.is_file() or seal.get('files',{}).get(relative)!=sha256(target):
            raise ValueError('Latest IBD summary artifact is missing, changed or undeclared.')
    manifest=json.loads(manifest_path.read_text())
    if (not cohort_manifest_current(manifest,repo_root)
            or manifest.get('ibd_source_policy')!={key:value for key,value in source.items() if key!='source_files'}):
        raise ValueError('Latest IBD summary manifest is stale.')
    return True


def install_ibd_summary_adapter(namespace):
    """Keep completed-IBD routing additive; older apps remain unaffected."""
    required=('active_nonmalignant_view','_verify_policy_summary_file','latest_cohort_mode',
              'requested_subexposures','IBD_RESULTS_DIR','IBD_DISEASES','load_json','BASE_DIR','InvalidInterimView')
    if namespace.get('_ibd_latest_summary_adapter_installed') or not all(name in namespace for name in required):
        return False
    old_load=namespace['load_json'];old_verify=namespace['_verify_policy_summary_file']
    def selected(path):
        candidate=Path(path)
        if (not namespace['latest_cohort_mode']() or 'cohort_latest' not in candidate.parts
                or not candidate.resolve().is_relative_to(Path(namespace['IBD_RESULTS_DIR']).resolve())):
            return None
        view=namespace['active_nonmalignant_view'](namespace['IBD_DISEASES'][0])
        return view if view and view.get('kind')=='policy' else None
    def check(path,allow_missing=False):
        if 'preprints_included' in Path(path).parts:
            from preprint_ui import verify_preprint_summary_asset
            if verify_preprint_summary_asset(path,namespace['BASE_DIR']):return True
            raise namespace['InvalidInterimView']('The preprint IBD summary source view could not be verified.')
        view=selected(path)
        if view is None:return False
        try:
            verify_latest_summary_asset(view,'yes' if namespace['requested_subexposures']() else 'no',
                                        namespace['BASE_DIR'],path,allow_missing)
        except (OSError,ValueError,KeyError,TypeError) as error:
            raise namespace['InvalidInterimView']('The latest-cohort IBD summaries could not be verified.') from error
        return True
    def load(filepath,default):
        if Path(filepath).name=='summary_manifest.json':check(filepath,allow_missing=True)
        return old_load(filepath,default)
    def verify(scope_key,path):
        if not check(path):return old_verify(scope_key,path)
    namespace['load_json']=load
    namespace['_verify_policy_summary_file']=verify
    namespace['_ibd_latest_summary_adapter_installed']=True
    return True
