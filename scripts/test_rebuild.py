#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Run with uv run --script test_rebuild.py. No browser or personal data required."""
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from unittest.mock import patch

with tempfile.TemporaryDirectory() as directory:
    Path(directory, "rebuild_plan.json").write_text(json.dumps({"plan": {}}))
    with patch.dict(os.environ, PLAN_DIR=directory, CDP_PORT="1"), patch.object(sys, "argv", ["rebuild.py", "missing"]):
        module = runpy.run_path(str(Path(__file__).with_name("rebuild.py")))
    with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, "", "target not found")):
        try:
            module["js"]("document.title")
        except RuntimeError:
            pass
        else:
            raise AssertionError("A bridge failure must stop the runner, not become an empty DOM read")
    assert module["pending_lists"]({"A", "B"}, {"A"}, {"A"}) == {"B"}
    assert module["pending_lists"]({"A"}, {"A"}, {"A"}) == set()
print("Runner failure and completeness checks passed")
