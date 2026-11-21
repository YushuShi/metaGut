"""Exercise the same fresh-process monthly model selection used by GitHub Actions."""
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace as Box
from unittest.mock import Mock, patch


def test_scheduled_screeners_receive_the_monthly_profile(tmp_path):
    from automation import monthly_profile

    subprocess.run(
        [sys.executable, __file__, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1], check=True,
        env={**os.environ, monthly_profile.ENV: monthly_profile.PROFILE},
    )


def exercise(tmp_path):
    from automation import monthly_parallel, monthly_profile as profile
    from scripts import run_claude_gemini_parallel_review as independent

    assert monthly_parallel.reviewer_models() == {"r2": profile.MODELS["opus"], "r3": profile.MODELS["gemini"]}
    from scripts import monthly_evidence_update as native

    for stage, role in (("first", "r1"), ("second", "sol"), ("full_text", "luna")):
        model = native.configured_screening_model(stage)
        assert model == profile.MODELS[role]
        answer = Box(model=model, output_text='{"results":[]}',
                     choices=[Box(message=Box(content='{"results":[]}'))])
        chat = Mock(return_value=Box(parse=lambda: answer, headers={}))
        responses = Mock(return_value=answer)
        client = Box(chat=Box(completions=Box(with_raw_response=Box(create=chat))), responses=Box(create=responses))
        with patch.object(native, "add_usage"):
            native.cornell_json_call(client, model, "system", "evidence", {}, exposure="Fiber", stage=stage)
        request = (responses if stage == "second" else chat).call_args.kwargs
        effort = request["reasoning"]["effort"] if stage == "second" else request["reasoning_effort"]
        assert effort == "xhigh" and request["extra_body"] == {"drop_params": False}
    for stage, role in (("claude_r2", "opus"), ("gemini_r3", "gemini")):
        assert independent.screening_request_parameters(stage) == {
            "reasoning_effort": profile.EFFORT[role], "drop_params": False}


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    exercise(Path(sys.argv[1]))
