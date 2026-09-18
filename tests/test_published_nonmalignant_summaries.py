"""Exercise the installed snapshot and every declared summary download offline."""
from pathlib import Path
from urllib.parse import urlencode

import app as web
from nonmalignant_disease_config import NEW_DISEASES
from scripts.rebuild_nonmalignant_summary import BASE, ROOT, read, verify_snapshot


def test_published_assets_and_summary_downloads_are_complete():
    pointer = read(ROOT / BASE / 'active_interim_view.json')
    manifest = verify_snapshot(ROOT, pointer)
    client = web.app.test_client()
    for mode in ('yes', 'no'):
        root = ROOT / BASE / pointer['view_path'] / 'subexposure_views' / mode / 'Plot'
        summaries = read(root / 'summary_manifest.json')
        assert {s['label'] for s in summaries['scopes'].values()} == set(NEW_DISEASES)
        assert summaries['screening_coverage'] == manifest['screening_coverage']
        for key, scope in summaries['scopes'].items():
            page = client.get('/summary?' + urlencode({'disease': scope['label'], 'include_subexposures': mode}))
            assert page.status_code == 200
            assert b'Screening incomplete' not in page.data
            for name, plot in scope['plots'].items():
                for locale in summaries['languages']:
                    response = client.get(f'/summary/plots/{key}/{name}?' + urlencode({'include_subexposures': mode, 'lang': locale}))
                    try:
                        assert response.status_code == (200 if plot['available'] else 404)
                        if plot['available']:
                            assert response.data == (root / plot['locales'][locale]).read_bytes()
                            assert response.mimetype == 'application/pdf'
                    finally:
                        response.close()
            for name, workbook in scope['workbooks'].items():
                response = client.get(f'/summary/workbooks/{key}/{name}?include_subexposures={mode}')
                try:
                    assert response.status_code == (200 if workbook['available'] else 404)
                    if workbook['available']:
                        assert response.data == (root / workbook['filename']).read_bytes()
                finally:
                    response.close()
    historical = client.get('/summary?disease=Colorectal+cancer')
    assert historical.status_code == 200
    assert b'Screening incomplete' not in historical.data


def test_published_analysis_caches_point_to_existing_images():
    pointer = read(ROOT / BASE / 'active_interim_view.json')
    root = ROOT / BASE / pointer['view_path']
    for cache_path in root.rglob('*.json'):
        if 'Cached_results' not in cache_path.parts:
            continue
        cache = read(cache_path)
        assert cache['screening_coverage'] == pointer['screening_coverage']
        for name in ('plot_url', 'funnel_plot_url', 'baujat_plot_url'):
            url = cache.get(name)
            if url:
                assert (ROOT / url.lstrip('/').split('?')[0]).is_file(), (cache_path, url)
