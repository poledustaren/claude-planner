import unittest

from helpers import ProjectCase, core, item
from planner import hooks


class HooksConsentCase(ProjectCase):
    def make(self, **extra):
        core.init(self.dir, "План", "проверка согласия в хуках", [item("Первый"), item("Второй")])
        plan = core.load(self.dir)
        plan.update(extra)
        core.save(self.dir, plan)
        return plan

    def test_subagent_gets_consent(self):
        self.make(deploy={"target": "master", "quote": "q", "source": "user",
                          "actions": ["пуш в origin", "рестарт сервиса"], "grant_id": 7})
        text = hooks.subagent({"cwd": self.dir, "session_id": "t"})["hookSpecificOutput"]["additionalContext"]
        self.assertIn("пуш в origin; рестарт сервиса", text)
        self.assertIn("Деплой: в мастер", text)
        self.assertIn("grant_id=7", text)
        self.assertIn("вне согласованного", text)

    def test_subagent_no_deploy_block(self):
        self.make()
        text = hooks.subagent({"cwd": self.dir, "session_id": "t"})["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("devopsmcp", text)

    def _stop_state(self, plan):
        hooks.save_state("t", {"turn": True, "plans": {self.dir: plan["created_at"]}})

    def test_stop_ignores_running_agent_item(self):
        plan = self.make()
        for it in plan["items"]:
            it["tier"] = "agent"
            it["status"] = "in_progress"
        core.save(self.dir, plan)
        self._stop_state(plan)
        self.assertEqual(hooks.hold_plan({"session_id": "t"}), {})

    def test_stop_mixed_hides_agent_item(self):
        plan = self.make()
        plan["items"][0]["tier"] = "agent"
        plan["items"][0]["status"] = "in_progress"
        plan["items"][1]["status"] = "in_progress"
        core.save(self.dir, plan)
        self._stop_state(plan)
        out = hooks.hold_plan({"session_id": "t"})
        self.assertEqual(out.get("decision"), "block")
        self.assertIn(plan["items"][1]["id"], out["reason"])
        self.assertNotIn(plan["items"][0]["id"] + " [", out["reason"])


if __name__ == "__main__":
    unittest.main()
