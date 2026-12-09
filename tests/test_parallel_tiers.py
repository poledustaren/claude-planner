"""Параллельные исполнители уровня основной сессии: воркер code-max (Opus) и встроенный субагент (tier agent)."""
import time
import unittest

from helpers import ProjectCase, core, flow, item, workers

OK = "def a():\n    return 42\n"
CHECK = ["python3 -c 'import a,sys; sys.exit(0 if a.a()==42 else 1)'"]


def agent(files=("b.py",), **kw):
    base = {"title": "Правка через субагента", "acceptance": "b() возвращает 7 после правки",
            "tier": "agent", "files": list(files), "verify": ["python3 -c 'import b,sys; sys.exit(0 if b.b()==7 else 1)'"],
            "context": "b.py:L1-L2 — функция b; на узлах ничего не трогать, только локальный файл"}
    base.update(kw)
    return base


class Tiers(ProjectCase):
    def init(self, items, **kw):
        return flow.init(self.dir, "План", "Параллельные исполнители в плане", items, **kw)

    def test_tier_lists(self):
        self.assertIn("code-max", core.WORKER_TIERS)
        self.assertIn("agent", core.TIERS)
        self.assertNotIn("agent", core.WORKER_TIERS)
        self.assertEqual(core.normalize_tier("opus", "x"), "code-max")
        self.assertEqual(core.normalize_tier("subagent", "x"), "agent")
        self.assertEqual(workers.tiers()["code-max"]["model"], "opus")

    def test_agent_item_defaults_and_validation(self):
        built = core.build_item(agent(files=()), "1", self.dir)  # files необязательны: работа может быть на узлах
        self.assertEqual(built["agent"], core.DEFAULT_AGENT)
        self.assertEqual(core.build_item(agent(agent="designer"), "1", self.dir)["agent"], "designer")
        with self.assertRaises(core.PlanError):
            core.build_item(item(agent="designer"), "1", self.dir)  # agent — только для tier agent
        with self.assertRaises(core.PlanError):
            core.build_item(agent(agent="bad name; rm"), "1", self.dir)
        with self.assertRaises(core.PlanError):
            core.build_item({"title": "Мелочь", "light": "trivial", "tier": "agent"}, "1", self.dir)

    def test_code_max_needs_files_and_runs_on_opus(self):
        with self.assertRaises(core.PlanError):
            core.build_item(item(tier="code-max"), "1", self.dir)
        self.scenario({"items": {"1": {"first": [["write", "a.py", OK]]}}})
        self.init([item(tier="code-max", files=["a.py"], verify=CHECK, context="a.py:L1-L2 — вернуть 42")])
        self.assertIn("Пункт 1: DONE", flow.run(self.dir))
        self.assertEqual(self.calls()[0]["model"], "opus")

    def test_agent_brief_returned_without_waiting_for_workers(self):
        self.scenario({"items": {"1": {"first": [["sleep", 4], ["write", "a.py", OK]]}}})
        self.init([item(tier="code", files=["a.py"], verify=CHECK), agent(agent="designer")],
                  deploy="master", deploy_quote="в мастер", actions=["коммит в ветку проекта"])
        t0 = time.time()
        out = flow.run(self.dir)
        self.assertLess(time.time() - t0, 3)  # оркестратору надо запустить субагента, воркера не ждём
        self.assertEqual(self.status("2"), "in_progress")
        self.assertFalse(core.find(self.plan(), "2").get("job"))  # не воркер — job нет
        self.assertIn('subagent_type="designer"', out)
        self.assertIn("run_in_background=true", out)
        self.assertIn("ОДНИМ сообщением", out)
        self.assertIn("Критерий приёмки: b() возвращает 7", out)
        self.assertIn("Согласовано на задачу (делать без переспроса): коммит в ветку проекта", out)
        self.assertIn("у субагентов", out)
        # следующий plan_run уже ждёт воркера, задание субагенту повторно не выдаёт
        out2 = flow.run(self.dir)
        self.assertIn("Пункт 1: DONE", out2)
        self.assertNotIn("subagent_type", out2)

    def test_agent_item_closed_only_explicitly(self):
        self.init([agent(), item()])
        flow.run(self.dir)
        self.write("out.txt", "x")
        out = flow.verify(self.dir)  # без item_ids — только свои main, пункт субагента не трогаем
        self.assertIn("Пункт 2: PASS", out)
        self.assertEqual(self.status("1"), "in_progress")
        self.write("b.py", "def b():\n    return 7\n")
        self.assertIn("Пункт 1: PASS", flow.verify(self.dir, ["1"], note="субагент поправил b.py"))
        self.assertEqual(self.status("1"), "done")

    def test_failed_agent_item_reissued(self):
        self.init([agent()])
        flow.run(self.dir)
        out = flow.verify(self.dir, ["1"])
        self.assertEqual(self.status("1"), "failed")
        self.assertIn("SendMessage", out)
        again = flow.run(self.dir, item_ids=["1"])
        self.assertIn("subagent_type=", again)
        self.assertEqual(self.status("1"), "in_progress")

    def test_agent_blocks_worker_on_same_file(self):
        self.init([agent(files=["a.py"]), item(tier="code", files=["a.py"], verify=CHECK)])
        out = flow.run(self.dir, wait=False)
        self.assertIn("правит пункт 1", out)
        self.assertEqual(workers.active_jobs(self.dir), [])

    def test_update_keeps_agent_type(self):
        self.init([agent(agent="designer")])
        flow.update(self.dir, changes=[{"id": "1", "title": "Правка через дизайнера"}])
        self.assertEqual(core.find(self.plan(), "1")["agent"], "designer")
        flow.update(self.dir, changes=[{"id": "1", "tier": "code"}])
        self.assertNotIn("agent", core.find(self.plan(), "1"))

    def test_scout_limit_not_raised_by_parallel(self):
        qs = [f"Где определена функция номер {n} и кто её вызывает?" for n in range(5)]
        with self.assertRaises(core.PlanError) as err:
            flow.scout(self.dir, qs)  # предел воркеров 6, а разведчиков по-прежнему 4
        self.assertIn("от 1 до 4", str(err.exception))
        orig = workers.max_parallel
        workers.max_parallel = lambda: 2
        try:
            with self.assertRaises(core.PlanError) as err:
                flow.scout(self.dir, qs[:3])
            self.assertIn("от 1 до 2", str(err.exception))
        finally:
            workers.max_parallel = orig

    def test_advice_points_main_to_parallel_tiers(self):
        self.write("c.py", "x = 1\n")
        notes = core.advice({"items": [core.build_item(item(files=[f]), str(n), self.dir)
                                       for n, f in enumerate(["a.py", "b.py"], 1)], "root": self.dir})
        self.assertTrue(any("code-max" in n and "agent" in n for n in notes))
        blind = core.advice({"items": [core.build_item(item(tier="code-max", files=["a.py"], context=""), "1", self.dir)],
                             "root": self.dir})
        self.assertTrue(any("почти без context" in n for n in blind))


if __name__ == "__main__":
    unittest.main()
