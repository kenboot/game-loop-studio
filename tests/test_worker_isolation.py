"""Workers run with a workbench-owned configuration, not whatever the person at this computer has installed."""
import json
import tempfile
import unittest
from pathlib import Path

from game_loop_studio import runner

ROOT = Path(__file__).resolve().parents[1]


class AntigravityProfileTest(unittest.TestCase):
    def setUp(self):
        (ROOT/".test-runs").mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT/".test-runs")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def test_own_profile_with_the_workbench_baseline(self):
        env = runner.agy_profile(self.home)
        folder = self.home/"worker-profiles"/"agy"
        self.assertEqual(Path(env["USERPROFILE"]),folder.resolve())
        self.assertEqual(env["HOME"],env["USERPROFILE"])
        config = json.loads((folder/".gemini"/"config"/"config.json").read_text("utf-8"))
        self.assertEqual(config["userSettings"],runner.AGY_BASELINE)
        self.assertNotIn("mcpServers",config)

    def test_keeps_what_the_program_wrote_and_restores_the_baseline(self):
        runner.agy_profile(self.home)
        path = self.home/"worker-profiles"/"agy"/".gemini"/"config"/"config.json"
        path.write_text(json.dumps({"plugins":{"swarm":{"enabled":True}},
                                    "userSettings":{"themeMode":"X","permissionPreset":"STRICT"}}),"utf-8")
        runner.agy_profile(self.home)
        config = json.loads(path.read_text("utf-8"))
        self.assertEqual(config["plugins"],{"swarm":{"enabled":True}})
        self.assertEqual(config["userSettings"]["themeMode"],"X")
        self.assertEqual(config["userSettings"]["permissionPreset"],runner.AGY_BASELINE["permissionPreset"])

    def test_broken_config_is_replaced(self):
        path = self.home/"worker-profiles"/"agy"/".gemini"/"config"/"config.json"
        path.parent.mkdir(parents=True)
        path.write_text("{not json","utf-8")
        runner.agy_profile(self.home)
        self.assertEqual(json.loads(path.read_text("utf-8"))["userSettings"],runner.AGY_BASELINE)


if __name__ == "__main__":
    unittest.main()
