"""Согласие на задачу: deploy none, actions, grant_id — собираются в начале, дальше не переспрашиваются."""
import os
import unittest
from unittest import mock

from helpers import ProjectCase, core, flow, item  # noqa: F401


def no_env():
    return mock.patch.dict(os.environ, {"HUB2_DEPLOY": ""})


ACTS = ["коммит в agent-hub", "git push origin agent-hub", "рестарт brief-service на vidak"]


class ConsentTest(ProjectCase):
    def init(self, items=None, **kw):
        return flow.init(self.dir, "План согласия", "Проверяем согласие на задачу в плане", items or [item()], **kw)

    def test_ask_text_lists_actions(self):
        with no_env(), self.assertRaises(core.PlanError) as cm:
            self.init()
        text = str(cm.exception)
        self.assertIn("Куда деплоим", text)
        self.assertIn("actions", text)
        self.assertIn("deploy=\"none\"", text)

    def test_none_needs_no_question(self):
        with no_env():
            self.init(deploy="none")
        d = self.plan()["deploy"]
        self.assertEqual((d["target"], d["source"]), ("none", "model"))
        self.assertIn("Деплой: никуда", core.render(self.plan()))

    def test_actions_recorded_with_quote(self):
        with no_env():
            out = self.init(deploy="master", deploy_quote="В мастер (Recommended)", actions=ACTS + [ACTS[0]])
        d = self.plan()["deploy"]
        self.assertEqual(d["actions"], ACTS)  # дубль схлопнут
        self.assertIn("grant_propose", out)   # подсказка оформить узлы разрешением devopsmcp
        self.assertIn("Согласовано на задачу (делать без переспроса): коммит в agent-hub", core.render(self.plan()))

    def test_actions_without_deploy_refused(self):
        with no_env(), self.assertRaises(core.PlanError) as cm:
            self.init(actions=ACTS)
        self.assertIn("вместе с deploy", str(cm.exception))

    def test_none_with_actions_needs_quote(self):
        with no_env(), self.assertRaises(core.PlanError):
            self.init(deploy="none", actions=["отправить отчёт в Mattermost"])
        with no_env(), self.assertRaises(core.PlanError):
            self.init(deploy="none", deploy_quote="давай", actions=["отправить отчёт в Mattermost"])
        with no_env():
            self.init(deploy="none", deploy_quote="Отчёт отправь в канал", actions=["отправить отчёт в Mattermost"])
        self.assertEqual(self.plan()["deploy"]["source"], "user")

    def test_bad_actions_refused(self):
        for bad in ([""], [1], {"a": 1}, ["ок"]):
            with no_env(), self.assertRaises(core.PlanError):
                self.init(deploy="master", deploy_quote="в мастер", actions=bad)

    def test_update_appends_actions_with_quote(self):
        with no_env():
            self.init(deploy="master", deploy_quote="в мастер", actions=ACTS[:1])
            with self.assertRaises(core.PlanError):
                flow.update(self.dir, actions=["мерж в master"])
            out = flow.update(self.dir, actions=["мерж в master", ACTS[0]], deploy_quote="Да, сливай в master")
        self.assertEqual(self.plan()["deploy"]["actions"], [ACTS[0], "мерж в master"])
        self.assertEqual(self.plan()["deploy"]["target"], "master")
        self.assertIn("мерж в master", out)
        self.assertIn("Да, сливай в master", self.plan()["history"][-1].get("note", ""))

    def test_new_deploy_answer_replaces_actions(self):
        with no_env():
            self.init(deploy="master", deploy_quote="в мастер", actions=ACTS)
            flow.update(self.dir, deploy="test", deploy_quote="нет, для теста")
        d = self.plan()["deploy"]
        self.assertEqual(d["target"], "test")
        self.assertNotIn("actions", d)  # смена ответа снимает прежнее согласие

    def test_grant_recorded_and_kept(self):
        with no_env():
            self.init(deploy="master", deploy_quote="в мастер", actions=ACTS)
            flow.update(self.dir, grant_id=231)
            flow.update(self.dir, actions=["рестарт nginx на vidak"], deploy_quote="рестарт тоже можно")
            self.assertEqual(self.plan()["deploy"]["grant_id"], 231)
            flow.update(self.dir, deploy="master", deploy_quote="всё же в мастер")
        self.assertEqual(self.plan()["deploy"]["grant_id"], 231)
        self.assertIn("grant_id=231", core.render(self.plan()))
        for bad in (0, -1, "x", True):
            with self.assertRaises(core.PlanError):
                flow.update(self.dir, grant_id=bad)

    def test_grant_alone_still_asks_deploy(self):
        with no_env():
            flow.init(self.dir, "Чеклист", "Чеклист без проверок с разрешением",
                      [{"title": "Мелочь", "light": "trivial"}], grant_id=5)
            self.assertEqual(self.plan()["deploy"], {"grant_id": 5})
            with self.assertRaises(core.PlanError) as cm:
                flow.update(self.dir, add=[item()])
        self.assertIn("Куда деплоим", str(cm.exception))

    def test_hub_env_takes_actions(self):
        with mock.patch.dict(os.environ, {"HUB2_DEPLOY": "test"}):
            self.init()
            flow.update(self.dir, actions=["выкат на стенд test"], deploy_quote="выкати на стенд")
        d = self.plan()["deploy"]
        self.assertEqual((d["target"], d["source"], d["actions"]), ("test", "hub", ["выкат на стенд test"]))

    def test_hold_reminds_consent(self):
        with no_env():
            self.init(deploy="master", deploy_quote="в мастер", actions=ACTS)
            out = flow.update(self.dir, hold="ждём согласия на пуш")
        self.assertIn("Согласовано на задачу: коммит в agent-hub", out)
        self.assertIn("Посреди задачи спрашивают только", out)

    def finish_out(self, **kw):
        with no_env():
            self.init(**kw)
            self.write("out.txt", "ok")
            flow.verify(self.dir, ["1"], note="сделал файл")
            return flow.finish(self.dir, "Файл создан и проверен")

    def test_finish_executes_consent(self):
        out = self.finish_out(deploy="master", deploy_quote="в мастер", actions=ACTS, grant_id=77)
        self.assertIn("выполни сейчас, не переспрашивая", out)
        self.assertIn("git push origin agent-hub", out)
        self.assertIn("grant_close(77)", out)
        self.assertNotIn("предложи пользователю", out)

    def test_finish_master_without_actions_asks_once(self):
        out = self.finish_out(deploy="master", deploy_quote="в мастер")
        self.assertIn("одним вопросом", out)

    def test_finish_none(self):
        out = self.finish_out(deploy="none")
        self.assertIn("результат локальный", out)

    def test_snapshot_hides_none_from_hub(self):
        with no_env():
            self.init(deploy="none")
        self.assertEqual(flow.snapshot(self.dir)["deploy"], "")


if __name__ == "__main__":
    unittest.main()
