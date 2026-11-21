"""The model and effort contract for scheduled nutrition evidence screening."""
import os
from contextlib import contextmanager

PROFILE = "2026-11-xhigh-v1"
ENV = "MONTHLY_SCREENING_PROFILE"
MODELS = {
    "r1": "gpt-6-luna",
    "sol": "gpt-6.1-sol",
    "opus": "claude-opus-5-5",
    "luna": "gpt-6-luna",
    "gemini": "gemini-3.8-flash",
    "adjudicator": "gpt-6-astra",
}
EFFORT = {role: ("high" if role == "gemini" else "xhigh") for role in MODELS}


def enabled():
    profile = os.environ.get(ENV, "")
    if profile and profile != PROFILE:
        raise ValueError(f"Unknown monthly screening profile {profile!r}")
    return profile == PROFILE


def specification():
    return {"id": PROFILE, "stages": {
        role: {"model": model, "reasoning_effort": EFFORT[role]}
        for role, model in MODELS.items()
    }}


def requested_effort(model):
    if enabled():
        for role, configured in MODELS.items():
            if model == configured:
                return EFFORT[role]
    return None


def request_options(model, *, responses=False):
    effort = requested_effort(model)
    if effort is None:
        return {}
    options = {"extra_body": {"drop_params": False}}
    if responses:
        options["reasoning"] = {"effort": effort}
    else:
        options["reasoning_effort"] = effort
    return options


@contextmanager
def scheduled():
    previous = os.environ.get(ENV)
    os.environ[ENV] = PROFILE
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(ENV, None)
        else:
            os.environ[ENV] = previous


def effort_record(model):
    effort = requested_effort(model)
    return {"reasoning_effort": effort} if effort else {}
