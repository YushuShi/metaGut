import pytest
from scripts import publish_interim_screening as export
from scripts import run_nonmalignant_extension as campaign


def test_incomplete_source_cannot_take_full_publication_path(tmp_path):
    campaign.write(tmp_path / 'coverage_manifest.json', {'publication_allowed': False})
    with pytest.raises(RuntimeError, match='full-publication path'):
        campaign.publish(tmp_path, object())
    with pytest.raises(RuntimeError, match='separate versioned namespace'):
        campaign.publish(tmp_path, object(), interim=True)


def test_verified_asset_bundle_rejects_changed_files_and_misleading_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(campaign, 'ROOT', tmp_path)
    base = tmp_path / 'combined' / campaign.RUN_NAME / 'interim_views/reviewed_fixture'
    asset = base / 'subexposure_views/no/Cached_results/fixture.json'
    campaign.write(asset, {'fixture': True})
    manifest = {'schema_version': 1, 'campaign': campaign.RUN_NAME,
        'publication_status': 'interim_screening_incomplete', 'view_path': 'interim_views/reviewed_fixture',
        'screening_coverage': {'incomplete': True, 'original_contexts': 100, 'retained_contexts': 99, 'deferred_contexts': 1},
        'asset_sha256': {str(asset.relative_to(tmp_path)): campaign.file_hash(asset)}}
    path = base / 'interim_manifest.json'
    campaign.write(path, manifest)
    assert export.verified_manifest(path) == manifest
    manifest['screening_coverage']['retained_contexts'] = 100
    campaign.write(path, manifest)
    with pytest.raises(RuntimeError, match='original denominator'):
        export.verified_manifest(path)
    manifest['screening_coverage']['retained_contexts'] = 99
    campaign.write(path, manifest)
    campaign.write(asset, {'fixture': 'changed'})
    with pytest.raises(RuntimeError, match='Interim asset'):
        export.verified_manifest(path)
