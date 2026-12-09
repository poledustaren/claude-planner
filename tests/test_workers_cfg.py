import json
import os

from helpers import ProjectCase, core, item, workers


class WorkersConfig(ProjectCase):
    def cfg(self, data):
        path = os.path.join(os.environ["HOME"], ".config", "claude-planner", "config.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)

    def test_max_parallel_default_and_override(self):
        self.assertEqual(workers.max_parallel(), 6)
        self.cfg({"max_parallel": 9})
        self.assertEqual(workers.max_parallel(), 9)

    def test_max_parallel_rejects_bad_values(self):
        for bad in (0, 13, "5", True, 2.5):
            self.cfg({"max_parallel": bad})
            self.assertEqual(workers.max_parallel(), 6)

    def test_code_max_tier(self):
        t = workers.tiers()["code-max"]
        self.assertEqual((t["model"], t["effort"], t["mode"], t["timeout"], t["budget"]), ("opus", "medium", "edit", 2400, 5.0))
        self.cfg({"tiers": {"code-max": {"budget": 7.0}}})
        self.assertEqual(workers.tiers()["code-max"]["budget"], 7.0)

    def test_prompt_deploy_none(self):
        os.environ["HUB2_DEPLOY"] = "none"
        plan = core.init(self.dir, "План", "цель плана достаточно длинная", [item(files=["a.py"], verify=["python3 -c \"import a\""])])
        self.assertIn("ничего не коммить и не пушить", workers.item_prompt(plan, plan["items"][0]))
