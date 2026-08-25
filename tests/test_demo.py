import subprocess
import sys
import unittest
from pathlib import Path


class DemoTests(unittest.TestCase):
    def test_clean_merge_demo_proves_the_failure_mode(self):
        root = Path(__file__).parents[1]
        result = subprocess.run(
            [sys.executable, "examples/clean_merge_demo.py"],
            cwd=root,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("SERIALIZE", result.stdout)
        self.assertIn("BREAK", result.stdout)
        self.assertEqual(2, result.stdout.count("Git merged both branches cleanly."))
        self.assertIn("TypeError", result.stdout)
        self.assertIn("ModuleNotFoundError", result.stdout)
        self.assertIn("Demo cleanup complete", result.stdout)
        # The third scenario must either report or skip, never fail the run.
        self.assertIn("Scenario 3", result.stdout)
        self.assertTrue(
            "Reported in: Python" in result.stdout or "Skipped: needs" in result.stdout,
            result.stdout[-400:],
        )
