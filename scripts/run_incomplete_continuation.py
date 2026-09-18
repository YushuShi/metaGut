"""Continue eligible native rounds in an explicitly incomplete, isolated subset.

This runner never publishes and never retries a terminally deferred native stage.
Each native model validator retains its existing initial call and one retry.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import continue_incomplete_screening as projection
from scripts import run_nonmalignant_extension as campaign

STAGES = ("validation-r2", "r3", "validation-r3", "reconcile")


def continue_stages(run, callbacks, validate, seal, reuse, safe_error, *, stages=STAGES):
    """Checkpoint every stage; an operational failure cannot cancel its peers."""
    path = run / "continuation_status.json"
    state = campaign.read(path, {"stages": {}})
    state.update(coverage_status="incomplete_operational_deferrals",
                 campaign_complete=False, publication_allowed=False)
    for stage in stages:
        prior = state["stages"].get(stage, {})
        if prior.get("status") == "complete":
            if not reuse(stage):
                raise RuntimeError("A completed continuation stage lost its native receipt: " + stage)
            continue
        if prior.get("status") in {"operationally_deferred", "dependency_deferred"}:
            continue  # User policy: preserve the error for later; no extra calls.
        if prior.get("status") == "running":
            raise RuntimeError("An interrupted stage needs its native checkpoint/billing audit before resumption: " + stage)
        needs = ("validation-r2",) if stage == "validation-r3" else (
            ("r3", "validation-r2", "validation-r3") if stage == "reconcile" else ())
        missing = [name for name in needs if state["stages"].get(name, {}).get("status") != "complete"]
        if missing:
            state["stages"][stage] = {"status": "dependency_deferred", "missing_stages": missing,
                "scientific_decisions_invented": 0}
            campaign.write(path, state)
            continue
        state["stages"][stage] = {"status": "running", "started_at": datetime.now().astimezone().isoformat()}
        campaign.write(path, state)
        try:
            if not reuse(stage):
                callbacks[stage]()
            validate(stage)
            seal(stage)
        except Exception as exc:
            state["stages"][stage].update(status="operationally_deferred",
                error_type=type(exc).__name__, reason=safe_error(exc), scientific_decisions_invented=0,
                native_ledgers_retained=True)
        else:
            state["stages"][stage]["status"] = "complete"
        state["stages"][stage]["finished_at"] = datetime.now().astimezone().isoformat()
        campaign.write(path, state)
        print(json.dumps({"stage": stage, "status": state["stages"][stage]["status"]}), flush=True)
    state["status"] = "eligible_stages_finished_with_incomplete_source_coverage"
    campaign.write(path, state)
    return state


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="Run model screening after projection validation.")
    args = parser.parse_args(argv)
    original = campaign.ROOT / "data/monthly_updates" / campaign.RUN_NAME
    run = original / "operational_continuations" / "r2_completed_subset_2026-09-14"
    with (original / ".extension.lock").open("a") as source_lock:
        fcntl.flock(source_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        monthly, comparison, engine, is_gut = campaign.configure_campaign(original, campaign.DEFAULT_END)
        coverage = projection.prepare_partial_r2(original, run)
        if not args.execute:
            print(json.dumps({key: coverage[key] for key in ("coverage_status", "completed_r2_contexts", "deferred_contexts", "publication_allowed")}))
            return 0
        with (run / ".extension.lock").open("a") as target_lock:
            fcntl.flock(target_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            monthly, comparison, engine, is_gut = campaign.configure_campaign(run, campaign.DEFAULT_END)
            campaign.configure_credentials(comparison, is_gut)
            from scripts import local_retry_policy
            set_stage = local_retry_policy.install(engine, comparison, run)

            def validation_r2():
                set_stage('validation-r2')
                campaign.prepare_validation(run, monthly, comparison, engine, is_gut)
                value = comparison.run_r2(run / "validation", workers=2)
                if value.get("status") != "complete":
                    raise RuntimeError("Validation R2 has operational deferrals; its native ledger is retained.")

            def primary_r3():
                set_stage('r3')
                monthly.full_text_review(run)
                monthly.finalize_evidence(run, run / "reports")

            def validation_r3():
                set_stage('validation-r3')
                value = comparison.run_r3(run / "validation", workers=2)
                if value.get("status") != "complete":
                    raise RuntimeError("Validation R3 has operational deferrals; its native ledger is retained.")

            def reconcile():
                set_stage('reconcile')
                from scripts.nonmalignant_reconciliation import reconcile as adjudicate
                primary, validation = campaign.normalized_packets(run, monthly, comparison, engine, is_gut)
                value = adjudicate(primary, validation, campaign.read(run / "candidates.json"), run / "reconciliation",
                    call_model=campaign.astra_transport(comparison),
                    full_text_loader=campaign.full_text_loader(run, monthly, comparison), retry_failed=False,
                    criteria={"eligibility": engine.SECOND_SCREEN_INSTRUCTIONS, "poolability": engine.FULL_TEXT_INSTRUCTIONS},
                    poolability_check=lambda row: campaign.poolable(engine, row))
                if not value.get("sealed"):
                    raise RuntimeError("Reconciliation retains operational deferrals for later review.")

            state = continue_stages(run, {
                "validation-r2": validation_r2, "r3": primary_r3,
                "validation-r3": validation_r3, "reconcile": reconcile},
                lambda stage: campaign.validate_completed_stage(run, stage, monthly, comparison, engine, is_gut),
                lambda stage: campaign.seal_stage_receipt(run, stage),
                lambda stage: campaign.reuse_completed_stage(run, stage, monthly, comparison, engine, is_gut),
                comparison.safe_error, stages=STAGES[:-1])
            projection.verify_partial_r2(run)
            initial_projection = run
            from scripts import project_completed_screening as completed
            ready = run / 'operational_continuations/source_ready_r3_2026-09-14'
            ready_coverage = completed.prepare_subset(run, ready, terminal=False)
            print(json.dumps({'projection': 'source_ready_r3', 'retained_contexts': ready_coverage['retained_contexts'],
                              'deferred_contexts': ready_coverage['deferred_contexts']}), flush=True)
            run = ready
            monthly, comparison, engine, is_gut = campaign.configure_campaign(run, campaign.DEFAULT_END)
            campaign.validate_completed_stage(run, 'validation-r2', monthly, comparison, engine, is_gut)
            campaign.seal_stage_receipt(run, 'validation-r2')
            if not (run / 'continuation_status.json').exists():
                campaign.write(run / 'continuation_status.json', {'stages': {'validation-r2': {'status': 'complete'}}})
            state = continue_stages(run, {'r3': primary_r3, 'validation-r3': validation_r3},
                lambda stage: campaign.validate_completed_stage(run, stage, monthly, comparison, engine, is_gut),
                lambda stage: campaign.seal_stage_receipt(run, stage),
                lambda stage: campaign.reuse_completed_stage(run, stage, monthly, comparison, engine, is_gut),
                comparison.safe_error, stages=('r3', 'validation-r3'))
            terminal = run / 'operational_continuations/common_terminal_2026-09-14'
            terminal_coverage = completed.prepare_subset(run, terminal, terminal=True)
            print(json.dumps({'projection': 'common_terminal', 'retained_contexts': terminal_coverage['retained_contexts'],
                              'deferred_contexts': terminal_coverage['deferred_contexts']}), flush=True)
            run = terminal
            monthly, comparison, engine, is_gut = campaign.configure_campaign(run, campaign.DEFAULT_END)
            monthly.finalize_evidence(run, run / 'reports')
            for stage in ('r3', 'validation-r2', 'validation-r3'):
                campaign.validate_completed_stage(run, stage, monthly, comparison, engine, is_gut)
                campaign.seal_stage_receipt(run, stage)
            if not (run / 'continuation_status.json').exists():
                campaign.write(run / 'continuation_status.json', {'stages': {
                    stage: {'status': 'complete'} for stage in ('r3', 'validation-r2', 'validation-r3')}})
            state = continue_stages(run, {'reconcile': reconcile},
                lambda stage: campaign.validate_completed_stage(run, stage, monthly, comparison, engine, is_gut),
                lambda stage: campaign.seal_stage_receipt(run, stage),
                lambda stage: campaign.reuse_completed_stage(run, stage, monthly, comparison, engine, is_gut),
                comparison.safe_error, stages=('reconcile',))
            projection.verify_partial_r2(initial_projection)
            completed.verify_projection(run)
            campaign.preservation_check(campaign.ROOT / "outputs" / campaign.RUN_NAME / "preservation_baseline.json",
                                        original / "preservation_check.json")
            print(json.dumps({"status": state["status"], "publication_allowed": False}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
