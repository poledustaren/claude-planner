"""Надзиратель одного воркера: отдельный процесс, переживает рестарт MCP-сервера.

Цикл для пункта плана: запустить claude → дождаться → прогнать проверки пункта →
при провале вернуть лог в ту же сессию воркера (доработка) → проверить снова.
Оркестратор в этом цикле не участвует и токенов на него не тратит.
"""
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time

from . import core, graph, workers

VERIFY_WAIT_CAP = 300
_ACTIVE_PROC: subprocess.Popen | None = None


def _update(job: dict, **fields) -> dict:
    return workers.update_job(job["root"], job["id"], **fields) or job


def _update_if_active(job: dict, **fields) -> tuple[dict, bool]:
    """Обновляет job.json под job.lock только если статус всё ещё в ACTIVE (не был убит до старта)."""
    ok = False

    def _apply(fresh: dict) -> bool:
        nonlocal ok
        if fresh.get("status") not in workers.ACTIVE:
            return False
        fresh.update(fields)
        ok = True
        return True

    fresh = workers.update_job(job["root"], job["id"], _apply) or job
    return fresh, ok


def _kill_proc_group(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    with contextlib.suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)


def _tel_fields(tel: dict) -> dict:
    out: dict = {}
    if tel.get("actual_model"):
        out["actual_model"] = tel["actual_model"]
    if tel.get("cost") or tel.get("in_tokens") or tel.get("out_tokens"):
        out["cost_usd"] = round(tel["cost"], 6)
        out["cost_estimated"] = bool(tel.get("cost_estimated"))
        out["tokens"] = {"in": tel["in_tokens"], "out": tel["out_tokens"],
                         "cache_read": tel["cache_read_tokens"], "cache_create": tel["cache_create_tokens"]}
    return out


def run_claude(job: dict, prompt: str, resume: bool) -> str | None:
    """Запускает одну сессию. Возвращает None при успехе или причину провала."""
    global _ACTIVE_PROC
    jdir = os.path.join(workers.jobs_dir(job["root"]), job["id"])
    cmd = workers.build_cmd(job, resume)
    with open(os.path.join(jdir, "stream.jsonl"), "ab") as out, open(os.path.join(jdir, "stderr.txt"), "ab") as err:
        try:
            proc = subprocess.Popen(cmd, cwd=job["root"], stdin=subprocess.PIPE, stdout=out, stderr=err,
                                    env=workers.child_env(), start_new_session=True)
        except OSError as exc:
            return f"claude не запустился: {exc}"
        _ACTIVE_PROC = proc
        try:
            proc.communicate(prompt.encode("utf-8"), timeout=job["timeout"])
        except subprocess.TimeoutExpired:
            _kill_proc_group(proc)
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc.communicate(timeout=5)
            return f"таймаут {job['timeout']}s"
        finally:
            _ACTIVE_PROC = None
    tel = workers.telemetry(job["root"], job["id"])
    if proc.returncode != 0 or not tel["finished"] or tel["is_error"]:
        tail = ""
        try:
            with open(os.path.join(jdir, "stderr.txt"), encoding="utf-8", errors="replace") as fh:
                tail = fh.read()[-300:].strip()
        except OSError:
            pass
        return f"claude завершился с ошибкой (rc={proc.returncode})" + (f": {tail}" if tail else "")
    return None


def _others_editing(job: dict) -> bool:
    return any(j["id"] != job["id"] and j["kind"] == "item" and j["status"] in workers.EDITING
               for j in workers.list_jobs(job["root"]))


def _norm_rel(path: str) -> str:
    while path.startswith("./"):
        path = path[2:]
    return path


def _paths_overlap(root: str, a_paths: list[str], b_paths: list[str]) -> bool:
    for a in a_paths:
        na = _norm_rel(a)
        a_dir = na.endswith("/") or (bool(na) and os.path.isdir(os.path.join(root, na)))
        a_pref = na.rstrip("/") + "/"
        for b in b_paths:
            nb = _norm_rel(b)
            b_dir = nb.endswith("/") or (bool(nb) and os.path.isdir(os.path.join(root, nb)))
            b_pref = nb.rstrip("/") + "/"
            if na == nb:
                return True
            if a_dir and nb.startswith(a_pref):
                return True
            if b_dir and na.startswith(b_pref):
                return True
    return False


def _related_others_editing(job: dict, item: dict | None = None) -> bool:
    """True, только если другой EDITING-воркер пересекается с пунктом по files или графу кода."""
    root = job["root"]
    others = [j for j in workers.list_jobs(root)
              if j["id"] != job["id"] and j["kind"] == "item" and j["status"] in workers.EDITING]
    if not others:
        return False
    plan = core.load(root, required=False)
    if plan is None:
        return True
    if item is None:
        try:
            item = core.find(plan, job["item_id"]) if job.get("item_id") else None
        except core.PlanError:
            return True
    if item is None:
        return True
    mine = core.file_paths(item)
    if not mine:
        return True
    other_sets: list[list[str]] = []
    for oj in others:
        try:
            oitem = core.find(plan, oj["item_id"]) if oj.get("item_id") else None
        except core.PlanError:
            return True
        if oitem is None:
            return True
        ofiles = core.file_paths(oitem)
        if not ofiles:
            return True
        if _paths_overlap(root, mine, ofiles):
            return True
        other_sets.append(ofiles)
    all_files = list(dict.fromkeys([*mine, *(p for s in other_sets for p in s)]))
    linked = graph.links(root, all_files)
    if not linked:
        return False
    mine_users = [u for f in mine for u in linked.get(f, ())]
    for ofiles in other_sets:
        if mine_users and _paths_overlap(root, mine_users, ofiles):
            return True
        other_users = [u for f in ofiles for u in linked.get(f, ())]
        if other_users and _paths_overlap(root, other_users, mine):
            return True
    return False


def _dirty_snapshot(root: str) -> dict[str, tuple[int, int]] | None:
    """Снимок изменённых/новых файлов git-дерева (mtime_ns, size) для отлова правок через Bash."""
    try:
        res = subprocess.run(["git", "-C", root, "status", "--porcelain", "-z", "-uall"],
                             capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    snap: dict[str, tuple[int, int]] = {}
    toks = res.stdout.split(b"\0")
    i = 0
    while i < len(toks) and toks[i]:
        entry = toks[i]
        i += 1
        if len(entry) < 4:
            continue
        code = entry[:2]
        rel = os.fsdecode(entry[3:])
        if code[:1] in (b"R", b"C") and i < len(toks):
            i += 1
        if rel == core.DIR or rel.startswith(core.DIR + "/"):
            continue
        full = os.path.join(root, rel)
        try:
            st = os.lstat(full)
            snap[rel] = (st.st_mtime_ns, st.st_size)
        except OSError:
            snap[rel] = (-1, -1)
    return snap


def supervise(job: dict) -> None:
    root, item_id = job["root"], job.get("item_id")
    prompt, resume = job["prompt"], bool(job.get("resume"))
    while True:
        job, active = _update_if_active(job, status="RUNNING", pid=os.getpid(), supervisor_pid=os.getpid())
        if not active:
            return
        before = _dirty_snapshot(root) if job["kind"] == "item" and not _others_editing(job) else None
        failure = run_claude(job, prompt, resume)
        tel = workers.telemetry(root, job["id"])
        tf = _tel_fields(tel)
        if failure:
            _update_if_active(job, status="FAILED", reason=failure, ended=time.time(), **tf)
            if item_id:
                core.set_status(root, item_id, "failed", f"воркер: {failure}", job=job["id"], expected_job=job["id"])
            return
        if job["kind"] != "item":
            _update_if_active(job, status="DONE", ended=time.time(), **tf)
            if job["kind"] == "scout":
                workers.cleanup_session(job)
            return
        plan = core.load(root)
        item = core.find(plan, item_id)
        if item.get("job") != job["id"]:
            _update_if_active(job, status="KILLED", reason="пункт передан другому воркеру", ended=time.time(), **tf)
            return
        touched = list(tel["touched"])
        if before is not None and not _others_editing(job):
            after = _dirty_snapshot(root) or {}
            for rel, meta in after.items():
                if before.get(rel) != meta and rel not in touched:
                    touched.append(rel)
        scope = workers.out_of_scope(item, touched, root=root)
        job, active = _update_if_active(job, out_of_scope=scope, **tf)
        if not active:
            return
        if "STATUS: BLOCKED" in tel["text"].upper():
            _update_if_active(job, status="FAILED", reason="воркер сообщил BLOCKED", ended=time.time(), **tf)
            core.set_status(root, item_id, "failed", "BLOCKED: " + tel["text"][:300],
                            job=job["id"], expected_job=job["id"])
            return
        job, active = _update_if_active(job, status="VERIFYING")
        if not active:
            return
        (item, ev), = core.verify_items(root, [item_id], by=job["id"], expected_job=job["id"])
        if ev.get("stale"):
            _update_if_active(job, status="KILLED", reason="пункт передан другому воркеру", ended=time.time(), **tf)
            return
        if not ev["passed"] and _related_others_editing(job, item):
            # Провал мог быть из-за незаконченных правок связанного воркера: ждём его и перепроверяем.
            job, active = _update_if_active(job, status="VERIFY_WAIT")
            if not active:
                return
            waited = time.time()
            while _related_others_editing(job, item) and time.time() - waited < VERIFY_WAIT_CAP:
                time.sleep(2)
            job, active = _update_if_active(job, status="VERIFYING")
            if not active:
                return
            (item, ev), = core.verify_items(root, [item_id], by=job["id"], expected_job=job["id"])
            if ev.get("stale"):
                _update_if_active(job, status="KILLED", reason="пункт передан другому воркеру", ended=time.time(), **tf)
                return
        if ev["passed"]:
            _update_if_active(job, status="DONE", ended=time.time(), **tf)
            workers.cleanup_session(job)
            return
        if job.get("fix_round", 0) >= job.get("max_fix", workers.MAX_FIX_ROUNDS):
            _update_if_active(job, status="FAILED", reason="проверки не прошли: " + core.fail_summary(ev)[:300],
                              ended=time.time(), **tf)
            return
        job, active = _update_if_active(job, fix_round=job.get("fix_round", 0) + 1)
        if not active:
            return
        if not core.set_status(root, item_id, "in_progress", job=job["id"], expected_job=job["id"]):
            return
        prompt, resume = workers.fix_prompt(item, ev), True


def _on_sigterm(_signum, _frame) -> None:
    _kill_proc_group(_ACTIVE_PROC)
    os._exit(143)


def main(argv: list[str]) -> int:
    job_dir = argv[1]
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(job_dir))))
    job_id = os.path.basename(os.path.abspath(job_dir))
    job = workers.read_job(root, job_id)
    if not job:
        return 2
    signal.signal(signal.SIGTERM, _on_sigterm)
    job, active = _update_if_active(job, pid=os.getpid(), supervisor_pid=os.getpid())
    if not active:
        return 0
    try:
        supervise(job)
    except Exception as exc:  # noqa: BLE001 — надзиратель обязан оставить честный статус
        _update_if_active(job, status="FAILED", reason=f"надзиратель упал: {type(exc).__name__}: {exc}"[:300],
                          ended=time.time())
        if job.get("item_id"):
            try:
                core.set_status(root, job["item_id"], "failed", "надзиратель упал",
                                job=job["id"], expected_job=job["id"])
            except core.PlanError:
                pass
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
