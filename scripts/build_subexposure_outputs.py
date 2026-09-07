"""Rebuild mode-specific UI plots and summary workbooks entirely from saved evidence."""
from pathlib import Path
import argparse
import json
import sys
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'scripts')]
from scripts import subexposure_views as views

def refresh_saved_views():
    views.build(generate_plots=True)
    reports = {}
    for mode in ('no', 'yes'):
        reports[mode] = build_summaries(views.OUT / mode, mode)
        views.write(views.OUT / mode / 'summary_build_audit.json', reports[mode])
    return reports


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--skip-caches',action='store_true')
    args=parser.parse_args()
    if not args.skip_caches:views.build(generate_plots=True)
    reports={}
    for mode in ('no','yes'):
        root=views.OUT/mode
        reports[mode]=build_summaries(root,mode)
        views.write(root/'summary_build_audit.json',reports[mode])
        print(mode,json.dumps(reports[mode]),flush=True)
    return reports

def annotate_workbook_modes(plot_root, mode):
    """Keep the established data sheets while labeling standalone downloads."""
    from openpyxl import load_workbook
    for path in plot_root.glob('*.xlsx'):
        book = load_workbook(path)
        if 'Analysis mode' in book.sheetnames:
            del book['Analysis mode']
        sheet = book.create_sheet('Analysis mode')
        sheet.append(['Setting', 'Value'])
        sheet.append(['Include subexposures', mode.title()])
        sheet.append(['Evidence', 'Saved screening and manual-review results'])
        sheet.column_dimensions['A'].width = 26
        sheet.column_dimensions['B'].width = 56
        sheet.freeze_panes = 'A2'
        book.save(path)
        book.close()


def mode_captioned(fn):
    def render(root, mode):
        from matplotlib.figure import Figure
        original = Figure.savefig
        def save(fig, *args, **kwargs):
            caption = fig.text(.99, .006, 'Include subexposures: ' + mode.title(),
                               ha='right', va='bottom', fontsize=8, color='#555555',
                               fontfamily='DejaVu Sans')
            try:
                return original(fig, *args, **kwargs)
            finally:
                caption.remove()
        Figure.savefig = save
        try:
            result = fn(root, mode)
            annotate_workbook_modes(root / 'Plot', mode)
            return result
        finally:
            Figure.savefig = original
    return render


@mode_captioned
def build_summaries(root,mode):
    from scripts import build_summary_plots
    manifest=build_summary_plots.build(root/'Cached_results',root/'Plot')
    manifest['include_subexposures']=mode
    views.write(root/'Plot/summary_manifest.json',manifest)
    return {'mode':mode,'scopes':len(manifest['scopes']),'pdf_files':len(list((root/'Plot').rglob('*.pdf'))),'workbooks':len(list((root/'Plot').glob('*.xlsx')))}

if __name__=='__main__':main()
