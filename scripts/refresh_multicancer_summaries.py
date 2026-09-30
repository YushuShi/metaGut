#!/usr/bin/env python3
"""Regenerate the four affected summary views after installing reviewed evidence."""
from concurrent.futures import ProcessPoolExecutor
import argparse,inspect,json,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from scripts import install_multicancer_revision as installer
from scripts import multicancer_revision as revision
from scripts import subexposure_policy as policy


def build_view(job):
    base_name,mode,diseases=job
    from scripts import build_summary_plots as builder
    base=ROOT/base_name/'subexposure_views'/mode
    cache=base/'Cached_results';plot=base/'Plot'
    original=builder.inventory
    def selected_inventory(root):
        return {d:[(path,e) for path,e in values
                   if any(policy.eligible_for_selection(row) for row in installer.read(path).get('studies',[]))]
                for d,values in original(root).items() if d in diseases}
    builder.inventory=selected_inventory
    old=installer.read(plot/'summary_manifest.json')
    options={'strict':True} if 'strict' in inspect.signature(builder.build).parameters else {}
    try:
        built=builder.build(cache,plot,**options)
    finally:
        builder.inventory=original
    old['scopes'].update(built['scopes'])
    old.update(generated_at=built['generated_at'],multicancer_revision_version=revision.VERSION)
    installer.write(plot/'summary_manifest.json',old)
    return {'view':base_name+'/subexposure_views/'+mode,'diseases':sorted(diseases),'scope_count':len(built['scopes'])}


def refresh(workers=2):
    packet=revision.load(ROOT/'combined')
    diseases={e['record']['cancer'] for e in packet['entries']}
    checkpoint=ROOT/'combined/multicancer_review/application_report.json'
    report=installer.read(checkpoint)
    if report['version']!=revision.VERSION:
        raise ValueError('Install the current reviewed evidence before refreshing summaries.')
    inputs={}
    for base in ['combined','combined/provisional_ui']:
        effective=ROOT/base/'effective_results.json'
        current=installer.read(effective)
        if current.get('multicancer_revision_version')!=revision.VERSION:
            raise ValueError('Effective evidence has not been installed in '+base)
        inputs[str(effective.relative_to(ROOT))]=installer.sha(effective)
        for mode in ['yes','no']:
            for path in (ROOT/base/'subexposure_views'/mode/'Cached_results').glob('*/*_incidence_true_all.json'):
                if installer.read(path).get('cancer') in diseases:
                    inputs[str(path.relative_to(ROOT))]=installer.sha(path)
    jobs=[(base,mode,diseases) for base in ['combined','combined/provisional_ui'] for mode in ['yes','no']]
    with ProcessPoolExecutor(max_workers=workers) as executor:
        rebuilt=list(executor.map(build_view,jobs))
    if any(installer.sha(ROOT/p)!=value for p,value in inputs.items()):
        raise RuntimeError('Source evidence changed during summary regeneration.')
    artifacts={}
    for base,mode,_ in jobs:
        plot=ROOT/base/'subexposure_views'/mode/'Plot'
        manifest=installer.read(plot/'summary_manifest.json')
        for disease in diseases:
            scope=manifest['scopes'][policy.key(disease)]
            for entry in scope.get('workbooks',{}).values():
                path=plot/entry['filename'];artifacts[str(path.relative_to(ROOT))]=installer.sha(path)
        artifacts[str((plot/'summary_manifest.json').relative_to(ROOT))]=installer.sha(plot/'summary_manifest.json')
    report.update(summaries_rebuilt=True,summary_views=rebuilt,summary_input_sha256=inputs,summary_artifact_sha256=artifacts)
    installer.write(checkpoint,report)
    print(json.dumps({'summary_views':rebuilt,'verified_inputs':len(inputs),'workbooks_and_manifests':len(artifacts)},indent=2))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workers',type=int,default=2)
    refresh(parser.parse_args().workers)
