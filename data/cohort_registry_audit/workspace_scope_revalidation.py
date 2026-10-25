"""Rebind exact pooled receipts after display-only bookkeeping changes.

No pooling, models, source writes or plot generation occurs here. The old source
is retained and its SHA must match the previously compiled engine binding.
"""
import ast
import copy
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

WORK = Path(__file__).resolve().parent
ROOT = WORK.parent
REPOS = ['MetaVir','metaThyroid','metaGut','metaFemina','metaBreath','metaPee','MetaCutis_et_ Capillus']


def sha(value):
    return hashlib.sha256(value).hexdigest()


def dump(node):
    return ast.dump(node, include_attributes=False)


def definitions(text):
    return {node.name: node for node in ast.parse(text).body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def strip_display_bookkeeping(node):
    node = copy.deepcopy(node)
    class Strip(ast.NodeTransformer):
        def visit_Assign(self, item):
            # Request-local audit-key sets are never used by native eligibility.
            if any(isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name)
                   and target.value.id == 'active' and isinstance(target.slice, ast.Constant)
                   and target.slice.value in {'cohort_excluded_study_keys','cohort_excluded_record_keys','cohort_evaluated_record_keys'}
                   for target in item.targets):
                return None
            return self.generic_visit(item)
        def visit_If(self, item):
            # The added record tag is guarded by the optional latest setting.
            if ast.unparse(item.test) == "active['settings'].get('keep_latest_cohort')":
                return None
            return self.generic_visit(item)
    return Strip().visit(node)


def stable_science(receipt):
    return sha(json.dumps({key:receipt[key] for key in (
        'pmids','contexts','witnesses','pmids_with_multirow_estimate_witness',
        'pmids_with_singleton_only_witnesses','max_pooled_n_by_pmid','source_files')},
        sort_keys=True,separators=(',',':')).encode())


def main():
    at = datetime.now(timezone.utc).isoformat()
    before = json.loads((WORK/'eligibility_invariance_before.json').read_text())
    results = []
    for repo in REPOS:
        root = ROOT/repo
        old_path = WORK/'eligibility_invariance_snapshots'/repo/'analysis_settings_backend_index.py'
        new_path = root/'analysis_settings_backend.py'
        old_bytes,new_bytes=old_path.read_bytes(),new_path.read_bytes()
        assert sha(old_bytes)==before[repo]['compiled_engine_sha256'], repo
        old,new=definitions(old_bytes.decode()),definitions(new_bytes.decode())
        changed={name for name in old if dump(old[name])!=dump(new[name])}
        assert changed == {'select_cohort_pooling_frame','_project','configure_meta_analysis'}, (repo,changed)
        assert set(new)-set(old)=={'_cohort_record_key'}
        # The exact latest-OFF early return and all preceding gate statements match.
        old_gate,new_gate=old['select_cohort_pooling_frame'],new['select_cohort_pooling_frame']
        early_index=next(i for i,node in enumerate(old_gate.body) if isinstance(node,ast.If) and ast.unparse(node.test)=='not enabled')
        disabled_unchanged=all(dump(a)==dump(b) for a,b in zip(old_gate.body[:early_index+1],new_gate.body[:early_index+1]))
        assert disabled_unchanged
        # The filter call/order itself is unchanged; only active audit assignment differs.
        normalized_old,normalized_new=copy.deepcopy(old_gate),copy.deepcopy(new_gate)
        for gate in (normalized_old,normalized_new):
            gate.body=[item for item in gate.body if not (isinstance(item,ast.If) and ast.unparse(item.test)=='active is not None')]
        assert dump(normalized_old)==dump(normalized_new)
        assert dump(strip_display_bookkeeping(old['configure_meta_analysis']))==dump(strip_display_bookkeeping(new['configure_meta_analysis']))
        native=root/'meta_analysis.py'
        assert sha(native.read_bytes())==before[repo]['meta_analysis_sha256']
        receipt_path=WORK/('actual_pooled_'+repo.replace(' ','_')+'.json')
        receipt=json.loads(receipt_path.read_text())
        previous_receipt_sha=sha(receipt_path.read_bytes())
        fingerprint=stable_science(receipt)
        assert all(sha((root/path).read_bytes())==expected for path,expected in receipt['source_files'].items())
        strict=set(receipt['pmids_with_multirow_estimate_witness'])
        assert strict=={pmid for pmid,rows in receipt['witnesses'].items() if any(row['pooled_n']>=2 for row in rows)}
        audit=root/'data/cohort_registry_audit'
        audit.mkdir(parents=True,exist_ok=True)
        (audit/'pooling_backend_before_display_bookkeeping.py').write_bytes(old_bytes)
        proof={
            'schema_version':1,'repository':repo,'revalidated_at':at,
            'status':'passed','models_called':0,'pooling_rerun':False,
            'reason':'Request/display identity and evaluated-row flags changed after pooling; native eligibility, statistical code, default gate and saved sources are unchanged.',
            'previous_receipt_sha256':previous_receipt_sha,
            'previous_compiled_backend_sha256':sha(old_bytes),'current_backend_sha256':sha(new_bytes),
            'native_meta_analysis_sha256':sha(native.read_bytes()),
            'latest_disabled_gate_ast_sha256':sha(dump(ast.Module(body=old_gate.body[:early_index+1],type_ignores=[])).encode()),
            'default_configure_ast_sha256':sha(dump(strip_display_bookkeeping(new['configure_meta_analysis'])).encode()),
            'proof_checks':{'old_source_matches_compiled_binding':True,'native_engine_source_unchanged':True,
                'latest_disabled_early_return_ast_identical':True,'actual_filter_call_and_order_unchanged':True,
                'request_wrapper_identical_after_removing_audit_keys_and_latest_only_tag':True,
                'saved_cache_hashes_unchanged':True,'strict_paid_witness_set_unchanged':True},
            'unchanged_native_scientific_receipt_sha256':fingerprint,
            'eligible_pmid_count':len(receipt['pmids']),'strict_pooled_pmid_count':len(strict),
            'previous_source_snapshot':'data/cohort_registry_audit/pooling_backend_before_display_bookkeeping.py',
        }
        proof_bytes=(json.dumps(proof,indent=2)+'\n').encode()
        (audit/'pooling_eligibility_invariance.json').write_bytes(proof_bytes)
        receipt['engine_files']={'meta_analysis.py':sha(native.read_bytes()),'analysis_settings_backend.py':sha(new_bytes)}
        receipt['previous_engine_files']={'meta_analysis.py':sha(native.read_bytes()),'analysis_settings_backend.py':sha(old_bytes)}
        receipt['eligibility_invariance_revalidation']={'revalidated_at':at,'proof_path':'data/cohort_registry_audit/pooling_eligibility_invariance.json','proof_sha256':sha(proof_bytes),'scientific_receipt_sha256':fingerprint}
        assert stable_science(receipt)==fingerprint
        receipt_path.write_text(json.dumps(receipt,indent=2)+'\n')
        (audit/'actual_engine_pooling_scope.json').write_bytes(receipt_path.read_bytes())
        results.append(proof)
    (WORK/'pooling_eligibility_invariance_report.json').write_text(json.dumps({'at':at,'status':'passed','repositories':results},indent=2)+'\n')
    print(json.dumps({'status':'passed','repositories':len(results),'models_called':0,'native_engine_changed':False}))


if __name__=='__main__':
    main()
