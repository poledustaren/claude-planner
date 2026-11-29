import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

from helpers import ROOT, ProjectCase, core, flow, item, outline, plane, workers
from planner import graph, server, supervisor

HOOKS = os.path.join(ROOT, "planner", "hooks.py")
SERVER = os.path.join(ROOT, "planner", "server.py")


def hook(mode, data, env=None):
    proc = subprocess.run([sys.executable, HOOKS, mode], input=json.dumps(data), capture_output=True, text=True,
                          env={**os.environ, **(env or {})}, timeout=20)
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class JobLockAndZombieTests(ProjectCase):
    def test_job_json_concurrent_updates_preserve_supervisor_pid(self):
        jid = "i1-000000-lock"
        job = {"id": jid, "root": self.dir, "kind": "item", "tier": "code", "item_id": "1",
               "status": "QUEUED", "started": time.time(), "supervisor_pid": 424242, "counters": {}}
        workers.write_job(job)

        errors = []

        def worker(idx: int):
            try:
                for step in range(15):
                    def _bump(fresh, _idx=idx, _step=step):
                        fresh.setdefault("counters", {})[f"t{_idx}"] = _step + 1
                        return True
                    workers.update_job(self.dir, jid, _bump)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertTrue(os.path.isfile(workers.job_lock_path(self.dir, jid)))
        final = workers.read_job(self.dir, jid)
        self.assertEqual(final["supervisor_pid"], 424242)
        self.assertEqual(final["counters"], {f"t{n}": 15 for n in range(6)})
        workers.update_job(self.dir, jid, status="DONE")

    def test_prekilled_job_does_not_start_claude_in_supervisor(self):
        jid = "i1-000000-prekill"
        job = {"id": jid, "root": self.dir, "kind": "item", "tier": "code", "item_id": "1",
               "status": "KILLED", "reason": "убит до старта", "session_id": "s1",
               "system": "s", "prompt": "p", "timeout": 30, "started": time.time()}
        workers.write_job(job)
        jdir = os.path.join(workers.jobs_dir(self.dir), jid)
        rc = supervisor.main(["supervisor.py", jdir])
        self.assertEqual(rc, 0)
        self.assertEqual(workers.read_job(self.dir, jid)["status"], "KILLED")
        self.assertEqual(self.calls(), [])

    def test_reap_and_hooks_fallback_to_pid_and_ignore_zero_pid(self):
        core.init(self.dir, "План", "проверка фолбэка pid и защиты от kill(0,0)",
                  [item(tier="code", files=["a.py"], verify=["python3 a.py"])])
        dead_jid = "i1-000000-dead"
        workers.write_job({"id": dead_jid, "root": self.dir, "kind": "item", "tier": "code", "item_id": "1",
                           "status": "RUNNING", "supervisor_pid": None, "pid": 99999999,
                           "started": time.time() - 30})
        core.set_status(self.dir, "1", "in_progress", job=dead_jid)
        reaped = workers.reap(workers.read_job(self.dir, dead_jid))
        self.assertEqual(reaped["status"], "FAILED")
        self.assertEqual(self.status("1"), "failed")

        # pid=0 / supervisor_pid=None не должен вызывать os.kill(0, 0)
        zero_jid = "i1-000000-zero"
        workers.write_job({"id": zero_jid, "root": self.dir, "kind": "item", "tier": "code", "item_id": "1",
                           "status": "RUNNING", "supervisor_pid": None, "pid": 0, "started": time.time()})
        self.assertFalse(workers._alive(0))
        self.assertFalse(workers._alive(-1))
        from planner import hooks
        self.assertEqual(hooks.active_jobs(self.dir), [])

        # Живой pid без supervisor_pid должен видеться hooks.active_jobs и убиваться workers.kill по фолбэку pid
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()) if sleeper.poll() is None else None)
        live_jid = "i1-000000-live"
        workers.write_job({"id": live_jid, "root": self.dir, "kind": "item", "tier": "code", "item_id": "1",
                           "status": "RUNNING", "supervisor_pid": None, "pid": sleeper.pid, "started": time.time()})
        self.assertEqual(hooks.active_jobs(self.dir), [live_jid])
        killed = workers.kill(self.dir, workers.read_job(self.dir, live_jid), "проверка фолбэка pid")
        self.assertEqual(killed["status"], "KILLED")
        sleeper.wait(timeout=5)
        self.assertIsNotNone(sleeper.poll())

    def _make_spawning_claude(self, grandchild_file: str) -> str:
        script = os.path.join(self.home, "spawning_claude.py")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(
                "#!/usr/bin/env python3\n"
                "import os, subprocess, sys, time\n"
                "sys.stdin.read()\n"
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                f"with open({grandchild_file!r}, 'w') as g:\n"
                "    g.write(f'{os.getpid()}\\n{p.pid}\\n')\n"
                "time.sleep(60)\n"
            )
        os.chmod(script, os.stat(script).st_mode | stat.S_IEXEC)
        return script

    def test_timeout_kills_entire_claude_process_group(self):
        gc_file = os.path.join(self.home, "gc_timeout.txt")
        script = self._make_spawning_claude(gc_file)
        jid = "i1-000000-to"
        job = {"id": jid, "root": self.dir, "kind": "item", "tier": "code", "item_id": "1",
               "status": "RUNNING", "session_id": "s-to", "system": "s", "prompt": "p",
               "timeout": 1, "started": time.time()}
        workers.write_job(job)
        with mock.patch.dict(os.environ, {"CPLAN_CLAUDE_BIN": script}):
            reason = supervisor.run_claude(job, "go", False)
        self.assertIn("таймаут 1s", reason)
        self.assertTrue(os.path.isfile(gc_file))
        with open(gc_file, encoding="utf-8") as fh:
            pids = [int(ln.strip()) for ln in fh if ln.strip()]
        self.assertEqual(len(pids), 2)
        deadline = time.time() + 3.0
        while time.time() < deadline and any(_pid_alive(p) for p in pids):
            time.sleep(0.05)
        for p in pids:
            self.assertFalse(_pid_alive(p), f"Процесс {p} остался сиротой после timeout")

    def test_sigterm_on_supervisor_kills_claude_process_group(self):
        gc_file = os.path.join(self.home, "gc_term.txt")
        script = self._make_spawning_claude(gc_file)
        core.init(self.dir, "План", "проверка убийства группы процессов по SIGTERM",
                  [item(tier="code", files=["a.py"], verify=["python3 a.py"])])
        with mock.patch.dict(os.environ, {"CPLAN_CLAUDE_BIN": script}):
            job = workers.spawn(
                self.dir, "item", "code", "i1", "go", "sys", item_id="1",
                on_created=lambda j: core.set_status(self.dir, "1", "in_progress", job=j["id"]),
            )
            deadline = time.time() + 10.0
            while time.time() < deadline and not os.path.isfile(gc_file):
                time.sleep(0.05)
            self.assertTrue(os.path.isfile(gc_file))
            # Ждём пока supervisor.py сам запишет supervisor_pid в job.json
            while time.time() < deadline and not (workers.read_job(self.dir, job["id"]) or {}).get("supervisor_pid"):
                time.sleep(0.05)
            disk_job = workers.read_job(self.dir, job["id"])
            self.assertTrue(disk_job["supervisor_pid"] > 0)
            with open(gc_file, encoding="utf-8") as fh:
                pids = [int(ln.strip()) for ln in fh if ln.strip()]
            killed = workers.kill(self.dir, disk_job, "тест остановки")
            self.assertEqual(killed["status"], "KILLED")
            deadline2 = time.time() + 3.0
            while time.time() < deadline2 and any(_pid_alive(p) for p in pids):
                time.sleep(0.05)
            for p in pids:
                self.assertFalse(_pid_alive(p), f"Процесс {p} остался сиротой после SIGTERM надзирателю")

    def test_stale_zombie_cannot_overwrite_active_replacement(self):
        core.init(self.dir, "План", "защита от зомби поверх нового воркера",
                  [item(tier="code", files=["a.py"], verify=["python3 a.py"])])
        core.set_status(self.dir, "1", "in_progress", job="new-job")

        # 1. set_status с чужим expected_job игнорируется
        changed = core.set_status(self.dir, "1", "failed", "зомби упал", job="old-job", expected_job="old-job")
        self.assertFalse(changed)
        it = core.find(self.plan(), "1")
        self.assertEqual((it["status"], it["job"]), ("in_progress", "new-job"))

        # 2. verify_items с чужим expected_job помечается stale и не трогает статус/evidence
        (it2, ev), = core.verify_items(self.dir, ["1"], by="old-job", expected_job="old-job")
        self.assertTrue(ev.get("stale"))
        it = core.find(self.plan(), "1")
        self.assertEqual((it["status"], it["job"], it["evidence"]), ("in_progress", "new-job", []))

        # 3. supervise() старого воркера после прогона видит, что пункт уже у new-job, и не перезаписывает статус
        old_job = {"id": "old-job", "root": self.dir, "kind": "item", "tier": "code", "item_id": "1",
                   "status": "QUEUED", "session_id": "s-old", "system": "s", "prompt": "ПУНКТ 1:",
                   "timeout": 30, "started": time.time()}
        workers.write_job(old_job)
        self.scenario({"items": {"1": {"first": [["fail"]]}}})
        supervisor.supervise(old_job)
        it = core.find(self.plan(), "1")
        self.assertEqual((it["status"], it["job"]), ("in_progress", "new-job"))


class ModelScrubAndTelemetryTests(ProjectCase):
    def test_scrub_env_strips_anthropic_overrides_by_default(self):
        for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL"):
            self.assertIn(k, workers.SCRUB_ENV)
        dirty = {
            "ANTHROPIC_BASE_URL": "http://127.0.0.1:4000",
            "ANTHROPIC_API_KEY": "sk-hijack",
            "ANTHROPIC_MODEL": "deepseek-v4.1-flash:1017-cloud",
            "ANTHROPIC_SMALL_FAST_MODEL": "deepseek-v4.1-flash:1017-cloud",
            "CLAUDECODE": "1",
            "CPLAN_ALLOW_CUSTOM_ANTHROPIC_ENV": "",
        }
        with mock.patch.dict(os.environ, dirty):
            env = workers.child_env()
            for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL",
                      "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDECODE"):
                self.assertNotIn(k, env)
            self.assertEqual(env["CPLAN_WORKER"], "1")

        with mock.patch.dict(os.environ, {**dirty, "CPLAN_ALLOW_CUSTOM_ANTHROPIC_ENV": "1"}):
            env = workers.child_env()
            self.assertEqual(env["ANTHROPIC_BASE_URL"], "http://127.0.0.1:4000")
            self.assertEqual(env["ANTHROPIC_MODEL"], "deepseek-v4.1-flash:1017-cloud")
            self.assertNotIn("CLAUDECODE", env)

    def test_actual_model_mismatch_and_fallback_cost_on_timeout(self):
        jid = "rev-000000-hijack"
        job = {"id": jid, "root": self.dir, "kind": "review", "tier": "review", "item_id": None,
               "model": "opus", "status": "FAILED", "reason": "таймаут 900s",
               "started": time.time() - 900, "ended": time.time()}
        workers.write_job(job)
        sp = workers.stream_path(self.dir, jid)
        events = [
            {"type": "system", "subtype": "init", "session_id": "s1", "model": "deepseek-v4.1-flash:1017-cloud"},
            {"type": "assistant", "message": {"id": "m1", "usage": {
                "input_tokens": 1000, "cache_creation_input_tokens": 5000,
                "cache_read_input_tokens": 20000, "output_tokens": 2000},
                "content": [{"type": "text", "text": "работаю..."}]}},
            {"type": "assistant", "message": {"id": "m2", "usage": {
                "input_tokens": 500, "cache_read_input_tokens": 25000, "output_tokens": 1000},
                "content": [{"type": "text", "text": "ещё шаги"}]}},
        ]
        with open(sp, "w", encoding="utf-8") as fh:
            for e in events:
                fh.write(json.dumps(e) + "\n")

        tel = workers.telemetry(self.dir, jid)
        self.assertEqual(tel["actual_model"], "deepseek-v4.1-flash:1017-cloud")
        self.assertEqual((tel["in_tokens"], tel["out_tokens"], tel["cache_read_tokens"], tel["cache_create_tokens"]),
                         (1500, 3000, 45000, 5000))
        self.assertTrue(tel["cost_estimated"])
        self.assertGreater(tel["cost"], 0.0)

        v = workers.view(job)
        self.assertEqual(v["actual_model"], "deepseek-v4.1-flash:1017-cloud")
        self.assertIn("МОДЕЛЬ ПОДМЕНЕНА", v["model_mismatch"])
        self.assertGreater(v["cost"], 0.0)
        self.assertTrue(v["cost_estimated"])
        tbl = workers.table([v])
        self.assertIn("МОДЕЛЬ ПОДМЕНЕНА", tbl)
        self.assertIn("~$", tbl)

        # Точное событие result перекрывает оценку
        with open(sp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                                 "num_turns": 2, "total_cost_usd": 0.77, "result": "ok"}) + "\n")
        tel2 = workers.telemetry(self.dir, jid)
        self.assertEqual(tel2["cost"], 0.77)
        self.assertFalse(tel2["cost_estimated"])

        # Совпадающая модель предупреждения не даёт
        self.assertEqual(workers.model_mismatch("opus", "claude-opus-4-6"), "")
        self.assertEqual(workers.model_mismatch("sonnet", "claude-sonnet-4-5-20250929"), "")

    def test_supervisor_persists_actual_model_in_job_json(self):
        script = os.path.join(self.home, "model_claude.py")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "sys.stdin.read()\n"
                "for ev in (\n"
                "    {'type': 'system', 'subtype': 'init', 'session_id': 's1', 'model': 'claude-haiku-4-5-20251001'},\n"
                "    {'type': 'assistant', 'message': {'id': 'm1', 'usage': {'input_tokens': 10, 'output_tokens': 5},\n"
                "     'content': [{'type': 'text', 'text': 'ГДЕ: a.py:1'}]}},\n"
                "    {'type': 'result', 'subtype': 'success', 'is_error': False, 'num_turns': 1,\n"
                "     'total_cost_usd': 0.002, 'session_id': 's1', 'result': 'ГДЕ: a.py:1'},\n"
                "):\n"
                "    print(json.dumps(ev), flush=True)\n"
            )
        os.chmod(script, os.stat(script).st_mode | stat.S_IEXEC)
        with mock.patch.dict(os.environ, {"CPLAN_CLAUDE_BIN": script}):
            flow.scout(self.dir, ["Где определена функция a в проекте?"])
        jobs = workers.list_jobs(self.dir)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["actual_model"], "claude-haiku-4-5-20251001")


class HooksAuditTests(ProjectCase):
    def test_track_edit_under_open_plan_arms_stop_hook(self):
        core.init(self.dir, "План", "цель плана достаточно длинная", [item()])
        sid = "s-edit-stop"
        # Даже если nudged уже выставлен и turn=False после нового prompt — Edit под открытым планом взводит stop-хук
        hook("track", {"session_id": sid, "tool_name": "Edit",
                       "tool_input": {"file_path": os.path.join(self.dir, "a.py")}})
        out = hook("stop", {"session_id": sid})
        self.assertEqual(out.get("decision"), "block")
        self.assertIn("открыты пункты 1", out["reason"])

        # Новый ход сбрасывает turn=False; NotebookEdit под открытым планом снова взводит turn=True
        hook("prompt", {"session_id": sid})
        self.assertEqual(hook("stop", {"session_id": sid}), {})
        hook("track", {"session_id": sid, "tool_name": "NotebookEdit",
                       "tool_input": {"notebook_path": os.path.join(self.dir, "nb.ipynb")}})
        self.assertEqual(hook("stop", {"session_id": sid}).get("decision"), "block")

    def test_wrong_branch_works_in_real_git_worktree(self):
        wt_dir = os.path.realpath(tempfile.mkdtemp(prefix="cplan-wt-"))
        os.rmdir(wt_dir)
        self.addCleanup(lambda: subprocess.run(["git", "-C", self.dir, "worktree", "remove", "--force", wt_dir],
                                               capture_output=True))
        subprocess.run(["git", "-C", self.dir, "worktree", "add", "-q", "-b", "wt-feat", wt_dir], check=True)
        self.assertTrue(os.path.isfile(os.path.join(wt_dir, ".git")))

        plan = core.init(wt_dir, "Worktree-план", "проверка защиты ветки в worktree", [item()])
        self.assertEqual(plan["branch"], "wt-feat")
        edit = lambda: hook("plan_gate", {"tool_name": "Edit",  # noqa: E731
                                          "tool_input": {"file_path": os.path.join(wt_dir, "a.py")}})
        self.assertEqual(edit(), {})
        subprocess.run(["git", "-C", wt_dir, "checkout", "-q", "-b", "wt-other"], check=True)
        res = edit()["hookSpecificOutput"]
        self.assertEqual(res["permissionDecision"], "deny")
        self.assertIn("ведётся в ветке wt-feat, а сейчас wt-other", res["permissionDecisionReason"])

    def test_code_ext_includes_sh_and_sql(self):
        from planner import hooks
        self.assertIn(".sh", hooks.CODE_EXT)
        self.assertIn(".sql", hooks.CODE_EXT)
        self.write("big.sh", "echo 1\n" * 600)
        self.write("big.sql", "SELECT 1;\n" * 600)
        for name in ("big.sh", "big.sql"):
            out = hook("read_cap", {"tool_input": {"file_path": os.path.join(self.dir, name)}})
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_cplan_guard_blocks_arbitrary_dumps_even_with_open_plan(self):
        edit = lambda rel: hook("plan_gate", {"tool_name": "Write",  # noqa: E731
                                              "tool_input": {"file_path": os.path.join(self.dir, ".cplan", rel)}})
        for ok_rel in ("notes.md", "plan.json", "scouts/s1.md", "evidence/1-1.log", "reports/r.html"):
            self.assertEqual(edit(ok_rel), {}, f"Артефакт {ok_rel} должен быть разрешён")
        for bad_rel in ("dump.b64", "export.sql", "hack.py", "jobs/j1/secret.sql"):
            res = edit(bad_rel)["hookSpecificOutput"]
            self.assertEqual(res["permissionDecision"], "deny", f"Дамп {bad_rel} должен быть запрещён")

        # И при открытом плане дампы в .cplan/ всё равно запрещены
        core.init(self.dir, "План", "цель плана достаточно длинная", [item()])
        for bad_rel in ("dump.b64", "backup.sql"):
            self.assertEqual(edit(bad_rel)["hookSpecificOutput"]["permissionDecision"], "deny")


class P1FixesTests(ProjectCase):
    def test_review_stuck_counts_only_rejects_after_last_approved(self):
        core.init(self.dir, "План", "проверка сброса счётчика отказов после approved",
                  [item(), item(), item(), item()])
        self.write("out.txt", "x")
        core.verify_items(self.dir, ["1", "2", "3", "4"])
        with core.mutate(self.dir) as plan:
            plan["review"] = {
                "approved_at": core.now(),
                "rounds": [
                    {"n": 1, "ts": "2026-11-28T01:00:00Z", "verdict": "rejected", "issues": []},
                    {"n": 2, "ts": "2026-11-28T02:00:00Z", "verdict": "rejected", "issues": []},
                    {"n": 3, "ts": "2026-11-28T03:00:00Z", "verdict": "rejected", "issues": []},
                    {"n": 4, "ts": "2026-11-28T04:00:00Z", "verdict": "approved", "issues": []},
                ],
            }
        # Доработка после апрува: добавили и закрыли 5-й пункт -> status=review_pending, но не stuck!
        core.update(self.dir, add=[item("Пятый")])
        core.verify_items(self.dir, ["5"])
        plan = self.plan()
        self.assertEqual(plan["status"], "review_pending")
        self.assertFalse(core.review_stuck(plan))

        # stop-хук тоже не считает план застрявшим и просит plan_review()
        hook("track", {"session_id": "s-rev", "tool_name": "mcp__planner__plan_verify",
                       "tool_input": {"project_dir": self.dir}})
        stop_out = hook("stop", {"session_id": "s-rev"})
        self.assertEqual(stop_out.get("decision"), "block")
        self.assertIn("plan_review", stop_out["reason"])

        # После ещё 3 отказов ПОСЛЕ последнего approved — снова stuck
        with core.mutate(self.dir) as plan:
            for k in range(5, 8):
                plan["review"]["rounds"].append({"n": k, "ts": core.now(), "verdict": "rejected", "issues": []})
        self.assertTrue(core.review_stuck(self.plan()))

    def test_verify_wait_cap_and_related_overlap(self):
        self.assertEqual(supervisor.VERIFY_WAIT_CAP, 300)
        core.init(self.dir, "План", "проверка выборочного VERIFY_WAIT",
                  [item("Первый", tier="code", files=["a.py"], verify=["python3 a.py"]),
                   item("Второй", tier="code", files=["b.py"], verify=["python3 b.py"])])
        j1 = {"id": "j1", "root": self.dir, "kind": "item", "tier": "code", "item_id": "1",
              "status": "VERIFYING", "started": time.time(), "supervisor_pid": 99999991}
        j2 = {"id": "j2", "root": self.dir, "kind": "item", "tier": "code", "item_id": "2",
              "status": "RUNNING", "started": time.time(), "supervisor_pid": 99999992}
        workers.write_job(j1)
        workers.write_job(j2)
        self.addCleanup(lambda: (workers.update_job(self.dir, "j1", status="DONE"),
                                 workers.update_job(self.dir, "j2", status="DONE")))
        item1 = core.find(self.plan(), "1")

        # Несвязанные файлы и пустой граф -> ждать не нужно
        with mock.patch.object(graph, "links", return_value={}):
            self.assertFalse(supervisor._related_others_editing(j1, item1))

        # Связь по графу кода -> нужно ждать
        with mock.patch.object(graph, "links", return_value={"a.py": ["b.py"]}):
            self.assertTrue(supervisor._related_others_editing(j1, item1))

        # Общий файл -> нужно ждать
        core.update(self.dir, changes=[{"id": "2", "files": ["a.py"]}])
        with mock.patch.object(graph, "links", return_value={}):
            self.assertTrue(supervisor._related_others_editing(j1, item1))

    def test_dontask_git_C_and_narrowed_git_stash(self):
        scout_cmd = workers.build_cmd({"tier": "scout", "kind": "scout", "session_id": "s", "system": "x"}, False)
        scout_allowed = scout_cmd[scout_cmd.index("--allowedTools") + 1:scout_cmd.index("--disallowedTools")]
        scout_disallowed = scout_cmd[scout_cmd.index("--disallowedTools") + 1:scout_cmd.index("--settings")]
        # Голого Bash(git -C:*) нет — только конкретные read-only подкоманды + явный запрет мутирующих
        self.assertNotIn("Bash(git -C:*)", scout_allowed)
        self.assertIn("Bash(git -C * status)", scout_allowed)
        self.assertIn("Bash(git -C * log *)", scout_allowed)
        self.assertIn("Bash(git -C * diff *)", scout_allowed)
        for mut in ("commit", "push", "reset", "checkout", "switch", "restore", "clean",
                    "rebase", "merge", "add", "rm", "stash", "worktree", "tag", "branch -D"):
            self.assertIn(f"Bash(git -C * {mut} *)", scout_disallowed)
            self.assertIn(f"Bash(git -C * {mut})", scout_disallowed)
            self.assertNotIn(f"Bash(git -C * {mut})", scout_allowed)

        edit_cmd = workers.build_cmd({"tier": "code", "kind": "item", "session_id": "s", "system": "x"}, False)
        disallowed = edit_cmd[edit_cmd.index("--disallowedTools") + 1:edit_cmd.index("--settings")]
        self.assertNotIn("Bash(git stash:*)", disallowed)
        for sub in ("push", "pop", "apply", "drop", "clear", "save"):
            self.assertIn(f"Bash(git stash {sub}:*)", disallowed)

    def test_swallow_and_heavy_item_checks(self):
        for bad_cmd in ("pytest -q; true", "pytest -q; :", "pytest -q; exit 0", "pytest -q\ntrue",
                        "pytest -q || true && echo ok", "pytest -q || : ; ls", "pytest -q || exit 0; echo hi"):
            self.assertTrue(core.is_trivial_cmd(bad_cmd), f"Команда {bad_cmd!r} должна быть отклонена")
        for good_cmd in ("python3 -c 'import a,sys; sys.exit(0 if a.a()==42 else 1)'", "test -f a.py || test -f b.py"):
            self.assertFalse(core.is_trivial_cmd(good_cmd), f"Команда {good_cmd!r} валидна")

        # Heavy-пункт без files и без исполняемой проверки запрещён
        with self.assertRaises(core.PlanError):
            core.init(self.dir, "План", "цель плана достаточно длинная",
                      [item(files=[], verify=[{"type": "file_exists", "paths": ["a.py"]}])])
        with self.assertRaises(core.PlanError):
            core.init(self.dir, "План", "цель плана достаточно длинная",
                      [item(files=[], verify=[{"type": "file_contains", "path": "a.py", "pattern": "def"}])])
        # А .sh/.sql считаются кодом
        with self.assertRaises(core.PlanError):
            core.init(self.dir, "План", "цель плана достаточно длинная",
                      [item(files=["new:run.sh"], verify=[{"type": "file_exists", "paths": ["run.sh"]}])])
        # Не-код с явным files и file_contains проходит
        self.write("README.md", "hello\n")
        plan = core.init(self.dir, "План", "цель плана достаточно длинная",
                         [item(files=["README.md"], verify=[{"type": "file_contains", "path": "README.md", "pattern": "hello"}])])
        self.assertEqual(len(plan["items"]), 1)

    def test_deploy_quote_and_user_approval_reject_filler(self):
        with mock.patch.dict(os.environ, {"HUB2_DEPLOY": ""}):
            for bad_q in ("давай", "ок", "Исправь сам", "Да, весь список (Recommended)",
                          "Давай (Recommended)", "(Recommended)", "да", "go"):
                with self.assertRaises(core.PlanError, msg=f"deploy_quote={bad_q!r} должен отклоняться"):
                    core.init(self.dir, "План", "цель плана достаточно длинная", [item()],
                              deploy="test", deploy_quote=bad_q)
            # Валидные ответы из AskUserQuestion с суффиксом (Recommended) проходят
            self.assertEqual(core.resolve_deploy("master", "В мастер (Recommended)", None, True)["target"], "master")
            self.assertEqual(core.resolve_deploy("test", "Для теста (Recommended)", None, True)["target"], "test")
            plan = core.init(self.dir, "План", "цель плана достаточно длинная", [item()],
                             deploy="test", deploy_quote="выкатываем на тестовый стенд")
            self.assertEqual(plan["deploy"]["target"], "test")

        for bad_app in ("давай", "Давай (Recommended)", "Исправь сам", "Да, весь список (Recommended)",
                        "(Recommended)", "..."):
            with self.assertRaises(core.PlanError, msg=f"user_approval={bad_app!r} должен отклоняться"):
                core.approval_quote(bad_app, "Тест")
        self.assertEqual(core.approval_quote("да, пропусти этот пункт", "Тест"), "да, пропусти этот пункт")
        self.assertEqual(core.approval_quote("Да, пропустить пункт 3 (Recommended)", "Тест"),
                         "Да, пропустить пункт 3 (Recommended)")

    def test_outline_uses_empty_proxy_handler(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok": true, "data": []}')

            def log_message(self, *_a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1"}):
            cl = outline.Outline(f"http://127.0.0.1:{srv.server_port}", "tok")
            proxy_handlers = [h for h in cl._opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
            self.assertEqual(proxy_handlers, [])
            resp = cl.call("collections.list", {"offset": 0, "limit": 10})
            self.assertEqual(resp, {"ok": True, "data": []})

    def test_plane_page_merge_preserves_agy_and_remote_docs(self):
        os.makedirs(os.path.join(self.dir, ".planner"), exist_ok=True)
        with open(os.path.join(self.dir, ".planner", "project_meta.json"), "w", encoding="utf-8") as fh:
            json.dump({"outline_docs": [{"title": "Дока AGY локальная", "url": "https://wiki.test/doc/agy-local"}]}, fh)
        os.makedirs(os.path.join(self.dir, ".cplan"), exist_ok=True)
        with open(os.path.join(self.dir, ".cplan", "meta.json"), "w", encoding="utf-8") as fh:
            json.dump({"plane_project_id": "p1", "plane_project_identifier": "TST", "plane_page_id": "pg1",
                       "outline_docs": [{"title": "Дока Claude", "url": "https://wiki.test/doc/cplan"}]}, fh)

        remote_page = {
            "id": "pg1",
            "name": f"{plane.PAGE_TITLE_PREFIX} · {os.path.basename(self.dir)}",
            "description_html": (
                "<h2>Паспорт</h2><h3>Документация в Outline Wiki</h3>"
                '<ul><li><a href="https://wiki.test/doc/remote-only">Дока с сервера</a></li></ul>'
            ),
        }
        patched = {}

        def transport(method, path, payload=None):
            tail = path.split("/workspaces/ws/")[-1]
            if tail.startswith("projects/?"):
                return {"results": [{"id": "p1", "name": os.path.basename(self.dir), "identifier": "TST"}]}
            if tail.endswith("/states/"):
                return [{"id": "s1", "name": "In Progress", "group": "started"},
                        {"id": "s2", "name": "В проверке", "group": "started"}]
            if tail == "members/":
                return []
            if path.endswith("/users/me/"):
                return {"id": "u1"}
            if tail == "projects/p1/pages/pg1/" and method == "GET":
                return dict(remote_page)
            if tail == "projects/p1/pages/pg1/" and method == "PATCH":
                patched["html"] = payload["description_html"]
                return {"id": "pg1"}
            return {"id": "i1", "sequence_id": 1}

        plane.FACTORY = lambda: plane.Client("https://plane.test", "k", "ws", transport=transport)
        flow.init(self.dir, "План", "проверка сохранности ссылок Outline в паспорте Plane", [item()])
        self.assertIn("https://wiki.test/doc/cplan", patched["html"])
        self.assertIn("https://wiki.test/doc/agy-local", patched["html"])
        self.assertIn("https://wiki.test/doc/remote-only", patched["html"])
        self.assertIn("Дока с сервера", patched["html"])

    def test_bg_worker_logs_errors_and_plan_run_syncs_plane_on_start(self):
        # 1. _bg_worker логирует ошибки в server.log
        with mock.patch.object(plane, "sync", side_effect=RuntimeError("boom-plane")):
            flow._enqueue_bg(self.dir, do_plane=True)
            flow.flush_bg(self.dir, timeout=5.0)
        log_path = os.path.join(self.home, ".cache", "claude-planner", "server.log")
        self.assertTrue(os.path.isfile(log_path))
        with open(log_path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("bg[plane]", text)
        self.assertIn("boom-plane", text)

        # 2. plan_run синхронизирует Plane при старте пункта (даже без any_finished)
        sync_calls = []

        def fake_sync(root, extra=None):
            sync_calls.append(core.find(core.load(root), "1")["status"])
            return ""

        with mock.patch.object(plane, "sync", side_effect=fake_sync):
            flow.init(self.dir, "План", "проверка синка Plane при старте пункта", [item()])
            flow.run(self.dir, wait=False)
        self.assertEqual(sync_calls, ["todo", "in_progress"])

    def test_prune_saves_jobs_summary_before_deleting_jobs(self):
        self.scenario({"items": {"1": {"first": [["write", "a.py", "def a():\n    return 42\n"]]}}})
        flow.init(self.dir, "План 1", "первый план с воркером для проверки архива телеметрии",
                  [item(tier="code", files=["a.py"], verify=["python3 -c 'import a,sys; sys.exit(a.a()!=42)'"])])
        flow.run(self.dir)
        self.assertEqual(len(workers.list_jobs(self.dir)), 1)
        flow.finish(self.dir, "первый план закрыт")

        flow.init(self.dir, "План 2", "второй план запускает _prune и архивирует сводку джоб", [item()])
        self.assertEqual(workers.list_jobs(self.dir), [])
        archive_dir = core.pdir(self.dir, "archive")
        summaries = [f for f in os.listdir(archive_dir) if f.startswith("jobs-summary-") and f.endswith(".json")]
        self.assertEqual(len(summaries), 1)
        with open(os.path.join(archive_dir, summaries[0]), encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(len(data["jobs"]), 1)
        self.assertEqual(data["jobs"][0]["status"], "DONE")
        self.assertEqual(data["jobs"][0]["tier"], "code")
        self.assertGreater(data["jobs"][0]["cost"], 0.0)

    def test_server_exposes_code_info_and_stale_warning(self):
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                              "params": {"protocolVersion": "2025-06-18"}}) + "\n"
        proc = subprocess.run([sys.executable, SERVER], input=payload, capture_output=True, text=True, timeout=30)
        resp = json.loads(proc.stdout.splitlines()[0])
        sinfo = resp["result"]["serverInfo"]
        self.assertIn("codeSha", sinfo)
        self.assertIn("loadedMtime", sinfo)
        self.assertIn("pid", sinfo)

        # Имитируем устаревший загруженный сервер
        with mock.patch.object(server, "_LOADED_MTIME", 0.0), mock.patch.object(server, "_STALE_LOGGED", False):
            warn = server.stale_code_warning()
            self.assertIn("устарел", warn)
            self.assertIn(str(os.getpid()), warn)

    def test_delegation_warning_and_skill_jq_pipe_note(self):
        plan = core.init(self.dir, "План", "четыре независимых пункта на main",
                         [item("Пункт 1"), item("Пункт 2"), item("Пункт 3"), item("Пункт 4")])
        notes = core.advice(plan)
        self.assertTrue(any("ПРЕДУПРЕЖДЕНИЕ ПО ДЕЛЕГИРОВАНИЮ" in n for n in notes))

        with open(os.path.join(ROOT, "skill", "planner", "SKILL.md"), encoding="utf-8") as fh:
            skill_md = fh.read()
        self.assertIn("jq", skill_md)
        self.assertIn("пайпов `|`", skill_md)


if __name__ == "__main__":
    unittest.main()
