"""A resumed presentation build must use an exact, complete staged preimage."""
import json
from types import SimpleNamespace
import pytest


@pytest.fixture
def checkpoint(tmp_path, monkeypatch):
    from scripts import refresh_summary_prediction_intervals as runner
    root=tmp_path/'repo';(root/'scripts').mkdir(parents=True)
    renderer=root/'scripts/build_summary_plots.py';renderer.write_text('renderer')
    (root/'scripts/plot_localization.py').write_text('labels')
    monkeypatch.setattr(runner,'ROOT',root)
    monkeypatch.setattr(runner,'plots',SimpleNamespace(__file__=str(renderer)))
    directory=tmp_path/'checkpoint';directory.mkdir()
    pdf=directory/'0.pdf';pdf.write_bytes(b'%PDF-1.4\ncomplete staged figure\n%%EOF\n')
    jobs=[{'target':root/'Plot/forest.pdf'}];sources={'Plot/summary.xlsx':'saved-workbook-sha'}
    data={'source_files':sources,'renderer_sha256':runner.sha(renderer),
          'localization_sha256':runner.sha(root/'scripts/plot_localization.py'),
          'figures':[{'index':0,'target':'Plot/forest.pdf','file':'0.pdf','sha256':runner.sha(pdf)}]}
    return runner,directory,jobs,sources,data,pdf


def test_checkpoint_reuses_exact_complete_pdf(checkpoint):
    runner,directory,jobs,sources,data,pdf=checkpoint
    (directory/'checkpoint.json').write_text(json.dumps(data))
    assert runner.load_checkpoint(directory,jobs,sources)=={0:pdf}


@pytest.mark.parametrize('problem',['source','renderer','target','bytes','incomplete'])
def test_checkpoint_rejects_changed_or_incomplete_inputs(checkpoint,problem):
    runner,directory,jobs,sources,data,pdf=checkpoint
    if problem=='source': data['source_files']={'changed':'input'}
    elif problem=='renderer': data['renderer_sha256']='changed'
    elif problem=='target': data['figures'][0]['target']='Plot/other.pdf'
    elif problem=='bytes': pdf.write_bytes(pdf.read_bytes()+b'changed')
    elif problem=='incomplete':
        pdf.write_bytes(b'%PDF-1.4\npartial')
        data['figures'][0]['sha256']=runner.sha(pdf)
    (directory/'checkpoint.json').write_text(json.dumps(data))
    with pytest.raises(ValueError): runner.load_checkpoint(directory,jobs,sources)
