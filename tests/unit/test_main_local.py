"""CLI tests for local folder targets.

versionpilot.main imports the agent graph, so these need langgraph installed, like
tests/unit/test_main.py.
"""
import json
import unittest.mock
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("langgraph")

from versionpilot.main import main, parse_args  # noqa: E402

_FAKE_RESULT = {
    "source": "local",
    "run_id": "local123",
    "project_path": "/tmp/project",
    "health_score": 81.0,
    "risk_level": "Low",
    "dependency_files": ["requirements.txt"],
    "dependencies": [
        {"name": "pydantic", "version": "1.10.13", "latest_version": "2.9.0",
         "gap_level": "major", "outdated": True, "freshness_status": "ok"},
    ],
    "dependency_metrics": {"total_dependencies": 1, "outdated_dependencies": 1},
}


class TestMainLocalTarget(unittest.TestCase):
    def test_target_defaults_to_current_folder(self) -> None:
        with patch.object(sys, "argv", ["prog"]):
            args = parse_args()
        self.assertEqual(args.repo_url, ".")

    def test_local_folder_runs_local_scan_and_writes_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = Path(tmpdir) / "out.json"
            argv = ["prog", tmpdir, "--output", str(out)]
            with patch.object(sys, "argv", argv), \
                 patch("versionpilot.main.analyze_local_project", return_value=_FAKE_RESULT) as scan, \
                 patch("versionpilot.main.run_pipeline") as remote:
                main()
            scan.assert_called_once()
            self.assertEqual(scan.call_args[0][0], tmpdir)
            remote.assert_not_called()
            self.assertEqual(json.loads(out.read_text())["source"], "local")

    def test_github_url_still_uses_remote_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            argv = ["prog", "https://github.com/org/repo", "--output", str(Path(tmpdir) / "o.json")]
            report = unittest.mock.MagicMock()
            report.to_dict.return_value = {"health_score": 70.0}
            with patch.object(sys, "argv", argv), \
                 patch("versionpilot.main.analyze_local_project") as scan, \
                 patch("versionpilot.main.run_pipeline", return_value=report) as remote:
                main()
            scan.assert_not_called()
            remote.assert_called_once()

    def test_no_dependency_file_exits_with_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            argv = ["prog", tmpdir, "--output", str(Path(tmpdir) / "o.json")]
            with patch.object(sys, "argv", argv), \
                 patch("sys.stderr") as stderr, \
                 self.assertRaises(SystemExit) as ctx:
                main()
            self.assertEqual(ctx.exception.code, 1)
            written = "".join(c.args[0] for c in stderr.write.call_args_list)
            self.assertIn("No dependency file found", written)

    def test_agent_mode_with_local_folder_exits(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            argv = ["prog", tmpdir, "--mode", "agent"]
            with patch.object(sys, "argv", argv), \
                 patch("versionpilot.main.analyze_local_project") as scan, \
                 self.assertRaises(SystemExit) as ctx:
                main()
            self.assertEqual(ctx.exception.code, 2)
            scan.assert_not_called()


if __name__ == "__main__":
    unittest.main()
