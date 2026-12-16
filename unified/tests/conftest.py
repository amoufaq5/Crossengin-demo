"""Shared test setup: every test starts from the same environment, wherever the suite runs.

The suite also runs inside ``local_s1.sh setup`` / ``runpod_s1.sh setup`` on the owner's machine, where the
script has set UCM_LOCAL, UCM_WORKSPACE, UCM_HOST_WORD and others, a GITHUB_TOKEN may be exported, and a real
nvidia-smi answers. Tests that need any of these set them explicitly; nothing is inherited.
"""
from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch):
    for name in list(os.environ):
        if name.startswith("UCM_") or name in ("GITHUB_TOKEN", "GIT_HTTP_LOW_SPEED_LIMIT",
                                               "GIT_HTTP_LOW_SPEED_TIME"):
            monkeypatch.delenv(name, raising=False)
    # --dry-run of the scripts names this GPU instead of asking a real nvidia-smi (runpod_s1.sh gpu_name)
    monkeypatch.setenv("UCM_DRY_RUN_GPU", "DRY-RUN GPU")
    yield
