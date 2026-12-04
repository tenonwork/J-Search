"""Run the frontend sort/search helpers through Node when available."""

import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEST_FILE = ROOT / "frontend" / "src" / "lib" / "utils.test.js"


class FrontendUtilityTests(unittest.TestCase):
    def test_sort_and_search_helpers(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is not available")

        completed = subprocess.run(
            [node, "--test", str(TEST_FILE)],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            completed.returncode,
            0,
            completed.stdout + completed.stderr,
        )


if __name__ == "__main__":
    unittest.main()
