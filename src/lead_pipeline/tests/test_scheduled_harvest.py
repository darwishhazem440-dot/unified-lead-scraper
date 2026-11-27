"""Offline tests for bin/scheduled_harvest.ps1 parameter forwarding and dry-run lock cleanup."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "bin" / "scheduled_harvest.ps1"


@unittest.skipUnless(sys.platform == "win32", "Windows PowerShell 5.1 test")
class TestScheduledHarvestPs1(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="harvest_ps1_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_ps1(self, *extra_args):
        cmd = [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(SCRIPT_PATH),
            "-Root",
            str(self.tmp),
            "-MinBattery",
            "0",
            *extra_args,
        ]
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=30)

    def test_default_uses_hiredly(self):
        res = self.run_ps1("-DryRun")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("--hiredly", res.stdout)
        self.assertNotIn("--apollo", res.stdout)
        self.assertFalse((self.tmp / ".harvest.lock").exists())

    def test_apollo_only_passes_apollo_and_port_and_max(self):
        res = self.run_ps1("-Apollo", "-ApolloPort", "9333", "-ApolloMax", "15", "-DryRun")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("--hiredly", res.stdout)
        self.assertIn("--apollo --apollo-port 9333 --apollo-max 15", res.stdout)
        self.assertFalse((self.tmp / ".harvest.lock").exists())

    def test_hiredly_and_apollo_combined_passes_both(self):
        res = self.run_ps1("-Hiredly", "-Apollo", "-DryRun")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("--hiredly", res.stdout)
        self.assertIn("--apollo --apollo-port 9222 --apollo-max 25", res.stdout)

    def test_fixture_and_pages_offline_dry_run_flags(self):
        fixture = self.tmp / "raw.json"
        pages = self.tmp / "pages.json"
        fixture.write_text(json.dumps([]), encoding="utf-8")
        pages.write_text(json.dumps({}), encoding="utf-8")
        res = self.run_ps1("-Fixture", str(fixture), "-Pages", str(pages), "-DryRun")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("--fixture", res.stdout)
        self.assertIn("--pages", res.stdout)
        self.assertNotIn("--hiredly", res.stdout)
        self.assertNotIn("--apollo", res.stdout)


if __name__ == "__main__":
    unittest.main()
