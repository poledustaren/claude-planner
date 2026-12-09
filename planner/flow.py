"""Операции планера, как их видит оркестратор: каждая возвращает короткий текст с итогом
и детерминированной подсказкой следующего шага. MCP-сервер только раскладывает вызовы сюда.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
import threading
import time

from . import core, hub, outline, plane, workers

REPORT_CAP = 3500
WIKI_TEXT_CAP = 6000
DIFF_CAP = 30000
DIFF_NOISE = ("*package-lock.json", "*pnpm-lock.yaml", "*yarn.lock", "*Cargo.lock", "*poetry.lock",
              "*.min.js", "*.min.css", "*.map")

ASYNC_BG = False  # включается в server.py: промежуточные plane.sync и hub.notify не тормозят ответы MCP
_BG_LOCK = threading.Lock()
_BG_PENDING: dict[str, list[bool]] = {}  # root -> [need_plane, need_hub]
_BG_THREADS: dict[str, threading.Thread] = {}


def _log_bg_error(label: str, root: str, exc: Exception) -> None:
    try:
        path = os.path.expanduser("~/.cache/claude-planner/server.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{core.now()} bg[{label}] {root}: {type(exc).__name__}: {exc}\n")
    except OSError:
        pass


def _bg_worker(root: str) -> None:
    while True:
        with _BG_LOCK:
            flags = _BG_PENDING.pop(root, None)
            if not flags:
                _BG_THREADS.pop(root, None)
                return
        do_plane, do_hub = flags
        if do_plane:
            try:
                plane.sync(root)
            except Exception as exc:  # noqa: BLE001 — фоновый синк не должен ронять процесс
                _log_bg_error("plane", root, exc)
        if do_hub:
            try:
                plan = core.load(root, required=False)
                if plan and hub.target(plan):
                    hub.notify(plan, snapshot(root))
            except Exception as exc:  # noqa: BLE001
                _log_bg_error("hub", root, exc)


def _enqueue_bg(root: str, do_plane: bool = False, do_hub: bool = False) -> None:
    with _BG_LOCK:
        cur = _BG_PENDING.setdefault(root, [False, False])
        cur[0] = cur[0] or do_plane
        cur[1] = cur[1] or do_hub
        t = _BG_THREADS.get(root)
        if t is None or not t.is_alive():
            t = threading.Thread(target=_bg_worker, args=(root,), daemon=True)
            _BG_THREADS[root] = t
            t.start()


def flush_bg(root: str | None = None, timeout: float = 15.0) -> None:
    """Дожидается фоновых синхронизаций Plane/Hub (перед finish и при завершении MCP-сервера)."""
    deadline = time.monotonic() + max(0.1, timeout)
    while True:
        with _BG_LOCK:
            threads = ([_BG_THREADS[root]] if root in _BG_THREADS else []) if root else list(_BG_THREADS.values())
        threads = [t for t in threads if t.is_alive()]
        if not threads or time.monotonic() >= deadline:
            return
        for t in threads:
            t.join(timeout=max(0.05, deadline - time.monotonic()))


def _sync_plane(root: str, force_sync: bool = False) -> str:
    """Синхронизирует с Plane: в MCP-сервере промежуточные PATCH уходят в фон, если задача уже создана."""
    if not force_sync and ASYNC_BG:
        plan = core.load(root, required=False)
        if plan and (plan.get("plane") or {}).get("issue_id"):
            _enqueue_bg(root, do_plane=True)
            return ""
    return plane.sync(root)


# ───────────────────────── подсказка следующего шага ─────────────────────────

def next_hint(root: str, plan: dict) -> str:
    if plan["status"] == "finished":
        return "План закрыт."
    if plan["status"] == "ready":
        return "Дальше: plan_finish(summary)."
    if plan["status"] == "docs_pending":
        return ("Дальше: документация. wiki_publish(project_dir, title, notes=\"решения и грабли из разговора, "
                "которых нет в плане\") — страницу напишет воркер по плану и диффу, тебе вернётся ссылка. Тема уже "
                "описана — дай тот же title: воркер обновит страницу. После — plan_finish(summary). Вики недоступна "
                "или пользователь от неё отказался — plan_finish(summary, user_approval=<его цитата>).")
    if plan["status"] == "review_pending":
        if core.review_stuck(plan):
            return ("Лимит раундов приёмки исчерпан: покажи пользователю блокеры и спроси решение; "
                    "закрыть можно только plan_finish(summary, user_approval=<цитата>).")
        rounds = core.review_rounds(plan)
        if rounds and rounds[-1]["verdict"] == "rejected" and rounds[-1]["ts"] >= core.last_closed_at(plan):
            return ("Приёмка отклонена: под каждый блокер добавь пункт доработки plan_update(add=[...]) со своей "
                    "проверкой либо оспорь через plan_review(notes=...).")
        return ("Дальше: plan_review(). Пользователь решил закрыть без приёмки — "
                "plan_finish(summary, user_approval=<его цитата>).")
    active = workers.active_jobs(root)
    ready = [i["id"] for i in core.ready_items(plan)]
    mains = [i["id"] for i in plan["items"] if i["status"] == "in_progress" and i["tier"] == "main"]
    agents = [i["id"] for i in plan["items"] if i["status"] == "in_progress" and i["tier"] == "agent"]
    failed_agents = [i["id"] for i in plan["items"] if i["status"] == "failed" and i["tier"] == "agent"]
    failed = [i["id"] for i in plan["items"] if i["status"] == "failed" and i["tier"] != "agent"]
    easy = [i["id"] for i in plan["items"] if i.get("light") and i["status"] in ("todo", "in_progress")]
    ready = [i for i in ready if i not in easy]
    mains = [i for i in mains if i not in easy]
    parts = []
    if easy:
        parts.append(f"пункты без проверки {', '.join(easy)}: сделай и закрой plan_verify(item_ids=[...], "
                     "note=\"что сделал и чем убедился\")")
    if ready:
        parts.append(f"готовы к старту {', '.join(ready)}: plan_run()")
    if mains and active:
        parts.append(f"пока работают воркеры ({len(active)}), делай свои пункты main {', '.join(mains)} и закрывай "
                     "их plan_verify(); после этого plan_run() дождётся воркеров")
    elif mains:
        parts.append(f"пункты main {', '.join(mains)} делаешь сам, затем plan_verify()")
    elif active:
        parts.append(f"работают воркеры ({len(active)}): plan_run() дождётся ближайшего")
    if agents:
        parts.append(f"пункты {', '.join(agents)} у субагентов: пришёл отчёт — plan_verify(item_ids=[…], note=\"что "
                     "сделал субагент\"); других дел нет — закончи ход, уведомление субагента разбудит тебя")
    if failed_agents:
        parts.append(f"у субагентов не прошли {', '.join(failed_agents)}: plan_show(item_id) → отправь лог тому же "
                     "субагенту (SendMessage) или plan_run(item_ids) — новое задание")
    if failed:
        parts.append(f"упали {', '.join(failed)}: plan_show(item_id) → plan_run(item_ids) вернёт воркеру лог "
                     "провала, plan_worker(steer) — с подсказкой, plan_update — если неверен сам пункт; пункт "
                     "больше не нужен или проверка потеряла смысл — спроси пользователя и закрой plan_skip")
    if plan.get("hold"):
        parts.append(f"план на паузе: {plan['hold']}")
    return "Дальше: " + ("; ".join(parts) if parts else "добавь пункты plan_update(add=[...]).")


def _tail(root: str, extra: str = "", sync_hub: bool = False) -> str:
    plan = core.load(root)
    if ASYNC_BG and not sync_hub:
        if hub.target(plan):
            _enqueue_bg(root, do_hub=True)
    else:
        hub.notify(plan, snapshot(root) if hub.target(plan) else None)
    return "\n".join(x for x in (extra, "План: " + core.status_line(plan), next_hint(root, plan)) if x)


# ───────────────────────── план ─────────────────────────

def init(project_dir: str, title: str, goal: str, items, review="auto", track="auto", passport: dict | None = None,
         docs="auto", deploy=None, deploy_quote=None, actions=None, grant_id=None) -> str:
    root = core.project_root(project_dir)
    if any(j["kind"] != "scout" for j in workers.active_jobs(root)):
        raise core.PlanError("В проекте ещё работают воркеры прошлого плана: plan_jobs(wait=true, mode=\"all\").")
    plan = core.init(root, title, goal, items, review=review, track=track, docs=docs, deploy=deploy,
                     deploy_quote=deploy_quote, actions=actions, grant_id=grant_id)
    _prune(root)
    notes = core.advice(plan)
    consent = plan.get("deploy") or {}
    if consent.get("actions") and not consent.get("grant_id"):
        notes.append("Согласие записано. Действия на узлах из него оформи сейчас, до работы, одним разрешением "
                     "devopsmcp: grant_propose → grant_approve, номер — plan_update(grant_id=N); дальше "
                     "exec_on(grant_id=N) без вопросов. Остальное из списка делай по ходу без переспроса.")
    sync = plane.sync(root, passport)
    waves = core.compute_waves(plan["items"])
    head = (f"План создан в {root}/{core.DIR}: {len(plan['items'])} пунктов, волн {max(waves.values())}, "
            f"приёмка {'нужна' if core.needs_review(plan) else 'не нужна'}, "
            f"вики {'нужна' if core.needs_docs(plan) else 'не требуется'}.")
    return _tail(root, "\n".join([head, *[f"Замечание: {n}" for n in notes], sync]).strip())


def _prune(root: str) -> None:
    """Новый план начинается с чистого листа: логи проверок и задания прошлого плана удаляются,
    свежая разведка (она идёт до plan_init) остаётся и попадает в стоимость плана.
    Перед удалением jobs/ сохраняем компактную сводку телеметрии в archive/jobs-summary-<ts>.json."""
    shutil.rmtree(core.pdir(root, "evidence"), ignore_errors=True)
    to_delete = [job for job in workers.list_jobs(root)
                 if job["kind"] != "scout" or time.time() - job.get("started", 0) > 6 * 3600]
    if to_delete:
        summary = []
        for job in to_delete:
            try:
                v = workers.view(job)
            except Exception:  # noqa: BLE001
                v = {}
            summary.append({
                "id": job["id"], "kind": job.get("kind"), "item_id": job.get("item_id"),
                "tier": job.get("tier"), "model": job.get("model"),
                "actual_model": v.get("actual_model") or job.get("actual_model") or "",
                "model_mismatch": v.get("model_mismatch") or "",
                "status": job.get("status"), "reason": job.get("reason", ""),
                "started": job.get("started"), "ended": job.get("ended"),
                "sec": v.get("sec", 0), "steps": v.get("steps", 0),
                "turns": v.get("turns", 0), "denials": v.get("denials", 0),
                "in_tokens": v.get("in_tokens", 0), "out_tokens": v.get("out_tokens", 0),
                "cache_read_tokens": v.get("cache_read_tokens", 0),
                "cache_create_tokens": v.get("cache_create_tokens", 0),
                "ctx": v.get("ctx", 0), "cost": v.get("cost", 0.0),
                "cost_estimated": bool(v.get("cost_estimated")),
                "fix_round": job.get("fix_round", 0),
                "touched": v.get("touched", []), "out_of_scope": job.get("out_of_scope") or [],
            })
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        try:
            core.atomic_write(core.pdir(root, "archive", f"jobs-summary-{stamp}.json"),
                              json.dumps({"archived_at": core.now(), "jobs": summary},
                                         ensure_ascii=False, indent=1))
        except OSError:
            pass
    for job in to_delete:
        workers.cleanup_session(job)
        shutil.rmtree(os.path.join(workers.jobs_dir(root), job["id"]), ignore_errors=True)


def update(project_dir: str, add=None, changes=None, hold=None, title=None, goal=None, remove=None,
           user_approval=None, branch=None, deploy=None, deploy_quote=None, actions=None, grant_id=None) -> str:
    root = core.project_root(project_dir)
    plan = core.update(root, add=add, changes=changes, hold=hold, title=title, goal=goal, remove=remove,
                       user_approval=user_approval, branch=branch, deploy=deploy, deploy_quote=deploy_quote,
                       actions=actions, grant_id=grant_id)
    notes = [f"Замечание: {n}" for n in core.advice(plan)] if add or changes or remove else []
    if plan.get("hold") and hold:
        notes.append("Пауза: " + core.consent_reminder(plan))
    if actions or deploy:
        notes += core.deploy_lines(plan)
    return _tail(root, "\n".join(x for x in ("План обновлён.", *notes, _sync_plane(root)) if x).strip())


def show(project_dir: str, item_id=None) -> str:
    root = core.project_root(project_dir)
    plan = core.load(root)
    if item_id not in (None, ""):
        return core.item_detail(plan, item_id)
    jobs = [workers.view(j) for j in workers.active_jobs(root)]
    return "\n".join(x for x in (core.render(plan).rstrip(), "Воркеры:\n" + workers.table(jobs) if jobs else "",
                                 next_hint(root, plan)) if x)


def skip(project_dir: str, item_id, reason: str, user_approval: str, item_ids=None, outcome: str = "skipped") -> str:
    root = core.project_root(project_dir)
    ids = [str(i).strip() for i in ([item_id] if item_id not in (None, "") else []) + list(item_ids or [])]
    core.approval_quote(user_approval, "Закрыть пункт без проверки")  # до остановки воркеров
    plan = core.load(root)
    for iid in ids:
        core.find(plan, iid)
    for job in workers.active_jobs(root):  # иначе надзиратель вернёт пункту статус уже после закрытия
        if str(job.get("item_id")) in ids:
            workers.kill(root, job, "пункт закрыт решением пользователя")
    core.skip(root, ids, reason, user_approval, outcome)
    what = "приняты пользователем без проверки" if outcome == "done" else "пропущены"
    return _tail(root, f"Пункты {', '.join(ids)}: {what}. {_sync_plane(root)}".strip())


# ───────────────────────── исполнение ─────────────────────────

def agent_brief(plan: dict, item: dict) -> str:
    """Задание встроенному субагенту на пункт tier agent: всё, что ему нужно, без разговора оркестратора."""
    lines = [f"Ты исполняешь пункт {item['id']} плана «{plan['title']}» в проекте {plan['root']}. "
             f"Цель плана: {plan['goal']}",
             f"Пункт: {item['title']}", f"Критерий приёмки: {item['acceptance']}"]
    if item["files"]:
        lines.append("Файлы (правь только их; new: — создать): " + ", ".join(item["files"]))
    if item["verify"]:
        lines.append("Проверки, которыми основная сессия примет пункт (cwd = корень проекта):\n" + "\n".join(
            f"- {c['type']}: {core.check_label(c)}" + (f" → в выводе {c['contains']!r}" if c.get("contains") else "")
            for c in item["verify"]))
    if plan.get("branch"):
        lines.append(f"Ветка: {plan['branch']} — не переключай и не создавай другие.")
    lines += core.deploy_lines(plan)
    if item.get("context"):
        lines.append("Контекст: " + item["context"])
    lines.append("Прогони проверки сам перед отчётом. Действия с побочным эффектом вне согласованного выше не делай. "
                 "План не меняй и пункт не закрывай — это сделает основная сессия. Отчёт — до 15 строк: изменённые "
                 "места (file:line), какие проверки прогнал и с каким результатом, что не вышло.")
    return "\n".join(lines)


def _agent_call(plan: dict, item: dict) -> str:
    desc = re.sub(r"\s+", " ", item["title"])[:40]
    return (f"### Пункт {item['id']}: Agent(subagent_type=\"{item.get('agent') or core.DEFAULT_AGENT}\", "
            f"description=\"{desc}\", run_in_background=true, prompt=<текст ниже>)\n{agent_brief(plan, item)}")


def _start_item(root: str, plan: dict, item: dict, fresh: bool, carry: str = "") -> str:
    """Стартует пункт: main — помечает в работе, agent — помечает и готовит задание, воркер — запускает."""
    if item["tier"] == "main":
        core.set_status(root, item["id"], "in_progress", job="")
        return f"{item['id']}: main — делаешь сам"
    if item["tier"] == "agent":
        core.set_status(root, item["id"], "in_progress", job="")
        return f"{item['id']}: agent ({item.get('agent') or core.DEFAULT_AGENT}) — запусти субагента, задание ниже"
    prev = [j for j in workers.list_jobs(root) if str(j.get("item_id")) == item["id"]]
    last_ev = item["evidence"][-1] if item["evidence"] else None
    resume = (not fresh and prev and prev[-1]["status"] == "FAILED" and last_ev and not last_ev["passed"]
              and str(prev[-1].get("reason", "")).startswith("проверки не прошли"))
    job = workers.spawn(
        root, "item", item["tier"], f"i{item['id']}",
        workers.fix_prompt(item, last_ev) if resume else workers.item_prompt(plan, item) + carry, workers.SYS_CODE,
        item_id=item["id"],
        resume_session=prev[-1]["session_id"] if resume else None,
        on_created=lambda j: core.set_status(root, item["id"], "in_progress", job=j["id"]))
    return f"{item['id']}: {item['tier']} ({job['model']}) → {job['id']}" + (" (доработка в той же сессии)" if resume else "")


def _finished_report(root: str, jobs: list[dict]) -> list[str]:
    lines = []
    for job in jobs:
        if job["status"] in workers.ACTIVE or job["kind"] != "item":
            continue
        v = workers.view(job)
        if job["status"] == "DONE":
            lines.append(f"Пункт {job['item_id']}: DONE, проверки прошли ({v['sec']}s, ${v['cost']})."
                         + (f" Правил вне пункта: {', '.join(v['out_of_scope'][:5])}." if v["out_of_scope"] else ""))
        else:
            lines.append(f"Пункт {job['item_id']}: {job['status']} — {v['reason']}\n  отчёт воркера: "
                         + (v["report"][:500].replace("\n", "\n  ") or "нет"))
    return lines


def _escalate(root: str, finished: list[dict]) -> tuple[list[str], set[str]]:
    """Пункт на младшей модели не прошёл проверки — без участия оркестратора перезапускается ярусом выше."""
    lines, escalated = [], set()
    for job in finished:
        if job["kind"] != "item" or job["status"] != "FAILED" or "BLOCKED" in str(job.get("reason", "")):
            continue
        cur_plan = core.load(root)
        cur_item = core.find(cur_plan, job["item_id"])
        if cur_item.get("job") != job["id"]:
            continue
        was = job["tier"]
        up = core.escalate(root, str(job["item_id"]))
        if not up:
            continue
        plan = core.load(root)
        item = core.find(plan, job["item_id"])
        ev = item["evidence"][-1] if item["evidence"] else None
        carry = ("\n\nПРЕДЫДУЩАЯ ПОПЫТКА младшей модели не прошла проверки, её правки остались в файлах — проверь "
                 "их и доведи:\n" + core.fail_report(item, ev, 800)) if ev and not ev["passed"] else ""
        try:
            lines.append(f"Пункт {item['id']}: {was} не справился — повышен: " + _start_item(root, plan, item, True, carry))
            escalated.add(job["id"])
        except core.PlanError as exc:
            lines.append(f"Пункт {item['id']}: повышен до {up}, старт отложен ({exc}) — plan_run(item_ids=[\"{item['id']}\"]).")
    return lines, escalated


def run(project_dir: str, item_ids=None, wait: bool | None = None, timeout: int = 600, fresh: bool = False,
        progress=None) -> str:
    root = core.project_root(project_dir)
    plan = core.load(root)
    if plan["status"] == "finished":
        raise core.PlanError("План закрыт. Новая работа — plan_init или plan_update(add=[...]).")
    explicit = [str(i) for i in item_ids] if item_ids else None
    deadline = time.time() + max(1, timeout)
    started, refused, reports, escalations, agent_calls = [], [], [], [], []
    any_finished = False
    first_round = True

    while True:
        plan = core.load(root)
        if first_round:
            targets = [core.find(plan, i) for i in explicit] if explicit else core.ready_items(plan)
            first_round = False
        else:
            # пункты main и agent ждут оркестратора: их стартует только первый проход
            targets = [] if explicit else [i for i in core.ready_items(plan)
                                           if i["tier"] in core.WORKER_TIERS and not i.get("light")]
        for item in targets:
            plan = core.load(root)
            item = core.find(plan, item["id"])
            gate = core.start_gate(plan, item)
            if gate:
                refused.append(f"{item['id']}: {gate}")
                continue
            try:
                started.append(_start_item(root, plan, item, fresh))
                if item["tier"] == "agent":
                    agent_calls.append(_agent_call(plan, item))
            except core.PlanError as exc:
                refused.append(f"{item['id']}: {exc}")
        active = workers.active_jobs(root)
        plan = core.load(root)
        has_main = any(i["status"] == "in_progress" and i["tier"] == "main" for i in plan["items"])
        # выданы задания субагентам — вернуть их оркестратору сразу, ждать воркеров он будет после запуска
        should_wait = (not has_main and not agent_calls) if wait is None else bool(wait) and not agent_calls
        if not should_wait or not active:
            break
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        _push_hub_state(root)
        jobs = workers.wait(root, sorted(j["id"] for j in active), "any", remaining, progress,
                            on_tick=lambda _jobs: _push_hub_state(root))
        finished = [j for j in jobs if j["status"] not in workers.ACTIVE]
        if not finished:
            break
        any_finished = True
        reports += _finished_report(root, finished)
        esc_lines, escalated = _escalate(root, finished)
        escalations += esc_lines
        # Выходим к оркестратору, если есть неэскалированный провал или появились его пункты main/light.
        hard_fail = any(j["kind"] == "item" and j["status"] != "DONE" and j["id"] not in escalated for j in finished)
        if hard_fail:
            break
        plan = core.load(root)
        ready = core.ready_items(plan)
        if any(i["tier"] in ("main", "agent") or i.get("light") for i in ready):
            break
        if not workers.active_jobs(root) and (explicit or not any(i["tier"] in core.WORKER_TIERS and not i.get("light")
                                                                 for i in ready)):
            break

    out = []
    if started:
        out.append("Запущено: " + "; ".join(started))
    if agent_calls:
        out.append(f"Задания субагентам ({len(agent_calls)}): запусти их сейчас ОДНИМ сообщением — все вызовы Agent "
                   "в одном ответе, run_in_background=true, prompt — текст задания дословно. Пока они работают, делай "
                   "свои пункты и plan_run(); отчёт субагента пришёл — plan_verify(item_ids=[…], note=…).\n\n"
                   + "\n\n".join(agent_calls))
    if refused:
        out.append("Не запущено: " + "; ".join(refused))
    out += reports
    out += escalations
    live = [workers.view(j) for j in workers.active_jobs(root)]
    if live:
        out.append("Работают:\n" + workers.table(live))
    if any_finished or started:
        sync = _sync_plane(root)
        if sync:
            out.append(sync)
    return _tail(root, "\n".join(x for x in out if x))


def jobs(project_dir: str, wait: bool = False, mode: str = "any", timeout: int = 600, progress=None) -> str:
    root = core.project_root(project_dir)
    if mode not in ("any", "all"):
        raise core.PlanError("mode: any (первый завершившийся) или all.")
    watched = {j["id"] for j in workers.active_jobs(root)}
    finished = []
    if wait and watched:
        finished = [j for j in workers.wait(root, sorted(watched), mode, timeout, progress,
                                            on_tick=lambda _jobs: _push_hub_state(root))
                    if j["status"] not in workers.ACTIVE]
    recent = [j for j in workers.list_jobs(root) if j["status"] in workers.ACTIVE or j["id"] in watched
              or time.time() - j.get("ended", 0) < 900]
    has_plan = core.load(root, required=False) is not None
    esc_lines = _escalate(root, finished)[0] if has_plan else []
    out = _finished_report(root, finished) + esc_lines
    out.append(workers.table([workers.view(j) for j in recent[-10:]]))
    if has_plan:
        return _tail(root, "\n".join(out))
    if finished:
        _push_hub_state(root)
    return "\n".join(out)


def verify(project_dir: str, item_ids=None, note: str | None = None) -> str:
    root = core.project_root(project_dir)
    plan = core.load(root)
    busy = {str(j["item_id"]) for j in workers.active_jobs(root) if j.get("item_id")}
    if item_ids:
        ids = [str(i) for i in item_ids]
        clash = [i for i in ids if i in busy]
        if clash:
            raise core.PlanError(f"Пункты {', '.join(clash)} ещё у воркеров — их проверит надзиратель. Жди plan_run().")
    else:
        # пункт agent в работе — его ещё делает субагент: проверяется только явным item_ids после его отчёта
        ids = [i["id"] for i in plan["items"] if i["id"] not in busy
               and not (i["tier"] == "agent" and i["status"] == "in_progress") and
               (i["status"] in ("in_progress", "failed") or (note and i.get("light") and i["status"] == "todo"))]
    if not ids:
        raise core.PlanError("Нечего проверять: нет пунктов в работе без воркера.")
    lines = []
    for item, ev in core.verify_items(root, ids, note=note):
        if item.get("light"):
            lines.append(f"Пункт {item['id']}: закрыт без проверки ({core.LIGHT[item['light']]}) — {ev['note'][:160]}")
            continue
        lines.append(f"Пункт {item['id']}: PASS → done (лог {ev['log']})" if ev["passed"] else core.fail_report(item, ev))
    sync = _sync_plane(root)
    return _tail(root, "\n".join(lines + ([sync] if sync else [])).strip())


def worker_ctl(project_dir: str, action: str, ref, hint: str | None = None, full: bool = False) -> str:
    root = core.project_root(project_dir)
    if action not in ("inspect", "logs", "kill", "retry", "steer"):
        raise core.PlanError("action: inspect | logs | kill | retry | steer.")
    job = workers.resolve(root, ref)
    if action == "inspect":
        v = workers.view(job, trail=12)
        return "\n".join([workers.table([v]), "Правил: " + (", ".join(v["touched"]) or "—"),
                          "Последние шаги:\n" + "\n".join(f"  {s}" for s in v["trail"])])
    if action == "logs":
        v = workers.view(job, trail=200 if full else 30)
        return "\n".join([workers.table([v]), "Отчёт:\n" + (v["report"][:8000 if full else REPORT_CAP] or "—"),
                          "Шаги:\n" + "\n".join(f"  {s}" for s in v["trail"])])
    if action == "kill":
        job = workers.kill(root, job)
        return _tail(root, f"{job['id']}: {job['status']}.")
    if job["kind"] != "item":
        raise core.PlanError("retry и steer работают только для пунктов плана.")
    if action == "steer" and not (hint or "").strip():
        raise core.PlanError("steer требует hint: что воркер делает не так и как надо.")
    job = workers.kill(root, job, "перезапуск оркестратором")
    plan = core.load(root)
    item = core.find(plan, job["item_id"])
    if item["status"] in core.CLOSED:
        raise core.PlanError(f"Пункт {item['id']} уже {item['status']}; переделать — plan_update(update=[{{id, reopen:true}}]).")
    gate = core.start_gate(plan, {**item, "status": "todo"})
    if gate:
        raise core.PlanError(f"Пункт {item['id']} не стартует: {gate}.")
    started = bool(workers.telemetry(root, job["id"])["ctx"])
    resume = action == "steer" and started
    if hint and not resume:
        with core.mutate(root) as plan:
            it = core.find(plan, item["id"])
            it["context"] = (it["context"] + f"\n[STEER] {hint.strip()}").strip()
            item = dict(it)
    prompt = (f"Корректировка от оркестратора: {hint.strip()}\nПродолжи пункт с её учётом и заверши отчётом "
              "в том же формате.") if resume else workers.item_prompt(plan, item)
    new = workers.spawn(root, "item", item["tier"], f"i{item['id']}", prompt, workers.SYS_CODE, item_id=item["id"],
                        resume_session=job["session_id"] if resume else None,
                        on_created=lambda j: core.set_status(root, item["id"], "in_progress", job=j["id"]))
    return _tail(root, f"Пункт {item['id']}: {'корректировка в той же сессии' if resume else 'перезапуск с нуля'} → {new['id']}.")


MAX_SCOUTS = 4  # разведчики — не больше 4 и не больше max_parallel из конфига


def scout(project_dir: str, questions, wait: bool = True, timeout: int = 300, progress=None) -> str:
    root = core.project_root(project_dir)
    if isinstance(questions, str):
        questions = [questions]
    limit = min(MAX_SCOUTS, workers.max_parallel())
    if not isinstance(questions, list) or not 1 <= len(questions) <= limit \
            or not all(isinstance(q, str) and len(q.strip()) >= 10 for q in questions):
        raise core.PlanError(f"questions: от 1 до {limit} конкретных вопросов (каждый ≥ 10 символов), "
                             "по одному на подсистему.")
    core._ensure_dir(root)
    started = [workers.spawn(root, "scout", "scout", f"scout{n}", q.strip(), workers.SYS_SCOUT)
               for n, q in enumerate(questions, 1)]
    scout_ids = [j["id"] for j in started]
    _push_hub_state(root, scout_ids=scout_ids)
    if not wait:
        return "Разведчики запущены: " + ", ".join(scout_ids) + ". Отчёты: plan_jobs(wait=true, mode=\"all\")."
    done = workers.wait(root, scout_ids, "all", timeout, progress,
                        on_tick=lambda _jobs: _push_hub_state(root, scout_ids=scout_ids))
    out = []
    for job, question in zip(done, questions):
        v = workers.view(job)
        head = f"## {question.strip()[:120]}\n({v['model']}, {v['status']}, {v['sec']}s, шагов {v['steps']}, ${v['cost']})"
        body = v["report"][:REPORT_CAP] or f"отчёта нет: {v['reason'] or 'ещё работает — plan_jobs(wait=true)'}"
        core.atomic_write(core.pdir(root, "scouts", job["id"] + ".md"), f"{head}\n\n{v['report']}\n")
        out.append(f"{head}\n{body}")
    _push_hub_state(root, scout_ids=scout_ids)
    return "\n\n".join(out)


# ───────────────────────── приёмка ─────────────────────────

def _git(root: str, *args: str) -> str:
    try:
        return subprocess.run(["git", "-C", root, *args], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def git_summary(root: str, base_rev: str, cap: int = DIFF_CAP) -> str:
    if not base_rev:
        return ""
    stat = _git(root, "diff", "--stat", base_rev, "--", ".", f":(exclude){core.DIR}")
    excludes = [f":(exclude){core.DIR}", *(f":(exclude,glob){pat}" for pat in DIFF_NOISE)]
    diff = _git(root, "diff", base_rev, "--", ".", *excludes)
    parts = []
    if stat.strip():
        parts.append("ИЗМЕНЕНО:\n" + stat.strip())
    budget = cap
    if diff.strip():
        cut = diff[:budget]
        parts.append("DIFF" + (f" (обрезан до {cap} символов, остальное: git diff {base_rev[:12]} -- <файл>)"
                               if len(diff) > budget else "") + ":\n" + cut)
        budget -= len(cut)
    new = [f for f in _git(root, "ls-files", "--others", "--exclude-standard").splitlines()
           if f.strip() and "__pycache__/" not in f and "node_modules/" not in f
           and not f.endswith((".pyc", ".log", ".min.js", ".min.css", ".map"))
           and os.path.basename(f) not in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "Cargo.lock", "poetry.lock")]
    if new:
        parts.append("НОВЫЕ ФАЙЛЫ (вне git, читай сам): " + ", ".join(new[:40]))
        for rel in new[:12]:
            try:
                with open(os.path.join(root, rel), encoding="utf-8") as fh:
                    text = fh.read(6000)
            except (OSError, UnicodeDecodeError):
                continue
            if budget <= 500:
                break
            parts.append(f"--- {rel}\n{text[:budget]}")
            budget -= len(text)
    return "\n\n".join(parts)


def review_prompt(plan: dict, notes: str | None, screenshots: list | None) -> str:
    rounds = core.review_rounds(plan)
    parts = [f"ЦЕЛЬ ПЛАНА: {plan['goal']}", "ПУНКТЫ:"]
    for it in plan["items"]:
        ev = it["evidence"][-1] if it["evidence"] else None
        stamp = it.get("manual") or (it.get("skip") if it["status"] == "skipped" else None)
        parts.append(f"- {it['id']} [{it['status']}] {it['title']}\n  приёмка: {it['acceptance']}\n  файлы: "
                     f"{', '.join(it['files']) or '—'}\n  проверки: "
                     + "; ".join(core.check_label(c) for c in it["verify"])
                     + (f"\n  закрыт решением пользователя без проверки ({stamp['reason']}) — это не дефект"
                        if stamp else
                        f"\n  проверки перезапущены только что: {'PASS' if ev['passed'] else 'FAIL'}" if ev else ""))
    if rounds and rounds[-1]["verdict"] == "rejected":
        parts.append("ПРОШЛЫЙ РАУНД ОТКЛОНЁН, блокеры были:\n" + "\n".join(
            f"- {i.get('file', '')}:{i.get('line', '')} {i['problem']}" for i in rounds[-1]["issues"]
            if i.get("severity") == "blocker") + "\nПроверь, что они устранены, и не выдвигай заново снятые.")
    if notes:
        parts.append("ЗАМЕЧАНИЯ ОРКЕСТРАТОРА: " + notes.strip())
    if screenshots:
        parts.append("СКРИНШОТЫ (открой Read и оцени глазами: наложения, обрезки, соответствие задаче): "
                     + ", ".join(str(s) for s in screenshots))
    summary = git_summary(plan["root"], plan.get("base_rev") or "")
    parts.append(summary or "Диффа нет (проект вне git): читай файлы пунктов сам.")
    return "\n\n".join(parts)


def _collect_review(root: str, job: dict) -> str:
    v = workers.view(job)
    data = v["structured"] if isinstance(v["structured"], dict) else None
    with core.mutate(root) as plan:
        rev = plan.setdefault("review", {})
        rev.pop("job", None)
        if job["status"] != "DONE" or data is None:
            core.event(plan, "review_error", note=v["reason"] or "нет структурного вердикта")
            return (f"Приёмщик не дал вердикт ({job['status']}: {v['reason'] or 'ответ не по схеме'}). Раунд не "
                    "засчитан — повтори plan_review().")
        issues = [i for i in data.get("issues") or [] if isinstance(i, dict) and i.get("problem")]
        blockers = [i for i in issues if i.get("severity") == "blocker"]
        verdict = "rejected" if blockers else "approved"
        rounds = rev.setdefault("rounds", [])
        rounds.append({"n": len(rounds) + 1, "ts": core.now(), "job": job["id"], "verdict": verdict, "issues": issues})
        if verdict == "approved":
            rev["approved_at"] = core.now()
        core.event(plan, "review_" + verdict)
    workers.cleanup_session(job)

    def fmt(i):
        where = f"{i.get('file', '')}:{i.get('line', '')}".strip(":")
        return (f"- [{i.get('severity')}] " + (f"п.{i['item_id']} " if i.get("item_id") else "")
                + (f"{where} — " if where else "") + i["problem"] + (f" → {i['fix']}" if i.get("fix") else ""))
    head = f"Приёмка, раунд {len(rounds)}: {verdict.upper()} ({v['model']}, {v['sec']}s, ${v['cost']})."
    return "\n".join([head, *[fmt(i) for i in blockers], *[fmt(i) for i in issues if i not in blockers][:8]])


def review(project_dir: str, wait: bool = True, timeout: int = 900, notes: str | None = None,
           screenshots: list | None = None, progress=None) -> str:
    root = core.project_root(project_dir)
    plan = core.load(root)
    pending = (plan.get("review") or {}).get("job")
    job = workers.read_job(root, pending) if pending else None
    if job is None:
        opened = [i["id"] for i in plan["items"] if i["status"] in core.OPEN]
        if opened or not plan["items"]:
            raise core.PlanError(f"Приёмка возможна, когда все пункты закрыты. Открыты: {', '.join(opened) or 'нет пунктов'}.")
        if core.review_approved(plan):
            raise core.PlanError("Приёмка уже пройдена и после неё ничего не менялось. Дальше: plan_finish(summary).")
        if core.review_stuck(plan):
            raise core.PlanError(next_hint(root, plan))
        rounds = core.review_rounds(plan)
        if rounds and rounds[-1]["verdict"] == "rejected" and rounds[-1]["ts"] >= core.last_closed_at(plan) \
                and not (notes or "").strip():
            raise core.PlanError(next_hint(root, plan))
        done_ids = core.recheckable(plan)
        broken = [(it, ev) for it, ev in core.verify_items(root, done_ids, by="review", recheck=True)
                  if not ev["passed"]] if done_ids else []
        if broken:
            raise core.PlanError("Перед приёмкой проверки прогнаны заново — есть регрессия, пункты вернулись в failed:\n"
                                 + "\n".join(core.fail_report(it, ev, 600) for it, ev in broken))
        plan = core.load(root)
        job = workers.spawn(root, "review", "review", "review", review_prompt(plan, notes, screenshots),
                            workers.SYS_REVIEW, schema=workers.REVIEW_SCHEMA)
        with core.mutate(root) as plan:
            plan.setdefault("review", {})["job"] = job["id"]
            core.event(plan, "review_start")
        _push_hub_state(root)
    if job["status"] in workers.ACTIVE:
        if not wait:
            return f"Приёмщик работает: {job['id']}. Результат: plan_review()."
        (job,) = workers.wait(root, [job["id"]], "all", timeout, progress,
                              on_tick=lambda _jobs: _push_hub_state(root)) or (job,)
        if job["status"] in workers.ACTIVE:
            return f"Приёмщик ещё работает ({job['id']}). Повтори plan_review() позже."
    return _tail(root, "\n".join(x for x in (_collect_review(root, job), _sync_plane(root)) if x))


def _outline():
    conn = outline.connect()
    if conn is None:
        raise core.PlanError("Outline не настроен: нужен ~/.config/claude-planner/outline.env (или agy-planner) с "
                             "OUTLINE_URL, OUTLINE_API_TOKEN, OUTLINE_COLLECTION.")
    return conn


def wiki_pages(project_dir: str, include_text: bool = False) -> str:
    root = core.project_root(project_dir)
    client, collection = _outline()
    project = os.path.basename(root)
    try:
        found = outline.list_pages(client, collection, project, include_text=include_text)
    except outline.OutlineError as exc:
        raise core.PlanError(str(exc)) from None
    if found is None:
        return (f"В коллекции {collection} ещё нет страницы «{outline.root_title(project)}». wiki_publish создаст её "
                "вместе с первой страницей проекта.")
    lines = [f"Страницы проекта в коллекции {collection}:"]
    for page in found["pages"]:
        lines.append(f"{'  ' * page['depth']}- {page['title']} — {page['url']} (обновлена {page.get('updatedAt') or '?'})"
                     + (" [защищена: правки уйдут в журнал]" if page.get("protected") else ""))
        if include_text and page.get("text"):
            lines.append("\n".join("    " + ln for ln in page["text"][:WIKI_TEXT_CAP].splitlines()))
    if found.get("truncated"):
        lines.append("… список обрезан")
    return "\n".join(lines)


def docs_prompt(root: str, plan: dict, title: str, notes, current: str) -> str:
    parts = [f"СТРАНИЦА: {title}", f"ПЛАН: {plan['title']}\nЦЕЛЬ: {plan['goal']}", "ПУНКТЫ:"]
    for it in plan["items"]:
        ev = it["evidence"][-1] if it["evidence"] else None
        proof = (f"без проверки ({core.LIGHT[it['light']]}): {it.get('done_note') or ''}" if it.get("light") else
                 "проверки: " + "; ".join(core.check_label(c) for c in it["verify"])
                 + (f" — {'PASS' if ev['passed'] else 'FAIL'}" if ev else ""))
        parts.append(f"- {it['id']} [{it['status']}] {it['title']}\n  результат: {it['acceptance']}\n  файлы: "
                     f"{', '.join(it['files']) or '—'}\n  {proof}")
    reports = [f"- пункт {v['item']}: {v['report'][:1200]}" for v in map(workers.view, workers.list_jobs(root))
               if v["kind"] == "item" and v["status"] == "DONE" and v["report"].strip()]
    if reports:
        parts.append("ОТЧЁТЫ ИСПОЛНИТЕЛЕЙ:\n" + "\n".join(reports[-12:]))
    if isinstance(notes, (list, tuple)):
        notes = "\n".join(f"- {n}" for n in notes if str(n).strip())
    if isinstance(notes, str) and notes.strip():
        parts.append("ЗАМЕТКИ ОРКЕСТРАТОРА (решения и грабли из разговора с пользователем):\n" + notes.strip()[:4000])
    parts.append(git_summary(root, plan.get("base_rev") or "", cap=20000) or "Диффа нет (проект вне git): читай файлы пунктов.")
    if current.strip():
        parts.append("ТЕКУЩИЙ ТЕКСТ СТРАНИЦЫ (обнови его, а не пиши заново):\n" + current[:WIKI_TEXT_CAP])
    return "\n\n".join(parts)


def _write_docs(root: str, plan: dict, title: str, notes, client, collection: str, timeout: int, progress) -> tuple[str, str]:
    """Страницу пишет дешёвый воркер по материалам плана; оркестратор получает ссылку и оглавление."""
    current = ""
    try:
        found = outline.list_pages(client, collection, os.path.basename(root), include_text=True) or {"pages": []}
        current = next((p.get("text") or "" for p in found["pages"] if p.get("title") == title), "")
    except outline.OutlineError:
        pass
    job = workers.spawn(root, "docs", "docs", "docs", docs_prompt(root, plan, title, notes, current), workers.SYS_DOCS)
    _push_hub_state(root)
    (job,) = workers.wait(root, [job["id"]], "all", timeout, progress,
                          on_tick=lambda _jobs: _push_hub_state(root)) or (job,)
    v = workers.view(job)
    text = re.sub(r"^```(?:markdown|md)?\s*\n|\n```\s*$", "", v["report"].strip())
    if job["status"] != "DONE" or len(text) < 200 or "## " not in text:
        why = v["reason"] or "ответ не похож на страницу"
        raise core.PlanError(f"Воркер документации не справился ({job['status']}: {why}). Повтори wiki_publish или "
                             "передай markdown сам.")
    workers.cleanup_session(job)
    heads = [ln[3:].strip() for ln in text.splitlines() if ln.startswith("## ")]
    return text, (f"Страницу написал воркер ({v['model']}, {v['sec']}s, ${v['cost']}), {len(text)} символов; "
                  f"разделы: {', '.join(heads[:10])}.")


def wiki_publish(project_dir: str, title: str, markdown: str | None = None, mode: str = "upsert",
                 parent_title: str | None = None, notes=None, timeout: int = 600, progress=None) -> str:
    root = core.project_root(project_dir)
    if not isinstance(title, str) or len(title.strip()) < 3:
        raise core.PlanError("title обязателен: заголовок страницы.")
    auto = not (isinstance(markdown, str) and markdown.strip())
    if not auto and len(markdown.strip()) < 80:
        raise core.PlanError("markdown слишком короткий: страница должна объяснять, что сделано, как устроено и как "
                             "проверять (≥ 80 символов).")
    if mode not in ("upsert", "append"):
        raise core.PlanError("mode: upsert (создать или заменить страницу) или append (дописать в конец).")
    plan = core.load(root, required=False)
    if plan and plan["status"] != "finished" and any(i["status"] in core.OPEN for i in plan["items"]):
        raise core.PlanError("Сначала закрой пункты плана: документация публикуется после последней проверки, "
                             "иначе она опишет не то, что получилось.")
    client, collection = _outline()
    wrote = ""
    if auto:
        if plan is None:
            raise core.PlanError("Без markdown страницу пишет воркер по материалам плана, а плана в проекте нет: "
                                 "передай markdown.")
        markdown, wrote = _write_docs(root, plan, title.strip(), notes, client, collection, timeout, progress)
    meta = plane.enrich_meta(root, plan)
    passport = (f"# {outline.root_title(os.path.basename(root))}\n\n- Назначение: {meta.get('features')}\n"
                f"- Стек: {meta.get('stack')}\n- Путь: `{root}`\n- Деплой и проверка: {meta.get('deploy_rules')}\n")
    try:
        res = outline.publish(client, collection, os.path.basename(root), title, markdown, mode=mode,
                              parent_title=parent_title, passport=passport)
    except outline.OutlineError as exc:
        raise core.PlanError(str(exc)) from None
    entry = {"title": res["title"], "url": res["url"], "mode": res["mode"], "doc_id": res["doc_id"]}
    meta = plane.load_meta(root)
    docs = [d for d in meta.get("outline_docs") or [] if d.get("url") != entry["url"]] + [entry]
    meta["outline_docs"] = docs
    plane.save_meta(root, meta)
    head = f"Опубликовано ({res['mode']}): {res['title']} — {res['url']}" + (f"\n{wrote}" if wrote else "")
    if plan is None:
        return head
    core.record_publication(root, entry)
    return _tail(root, "\n".join(x for x in (head, plane.sync(root)) if x))


def _evidence(item: dict) -> dict:
    """Последняя запись проверки пункта в форме события хаба."""
    ev = item["evidence"][-1]
    out = {"passed": bool(ev.get("passed")),
           "label": "; ".join(core.check_label(c) for c in item.get("verify") or [])[:500]}
    if ev.get("note"):
        out["note"] = str(ev["note"])[:4000]
    if ev.get("ts"):
        out["at"] = str(ev["ts"])[:100]
    return out


def _scout(job: dict) -> dict:
    """Бриф разведчика: вопрос из промпта задания, отчёт из телеметрии."""
    v = workers.view(job)
    out = {"id": job["id"], "question": str(job.get("prompt") or "").strip()[:300],
           "model": v["model"] or "", "status": v["status"], "sec": v["sec"]}
    if v["steps"]:
        out["steps"] = v["steps"]
    if v["report"]:
        out["brief"] = v["report"][:1500]
    return out


def _scout_event_pair(root: str, scout_ids: list[str] | None = None) -> tuple[dict, dict] | None:
    """Синтетический план и снимок фазы 1 (разведка) до plan_init или поверх старого finished-плана."""
    now = time.time()
    listed = workers.list_jobs(root)
    wanted = set(scout_ids) if scout_ids else None
    if wanted is not None:
        scout_jobs = [j for j in listed if j["kind"] == "scout" and j["id"] in wanted]
    else:
        scout_jobs = [j for j in listed if j["kind"] == "scout"
                      and (j["status"] in workers.ACTIVE or (j.get("ended") or now) >= now - 6 * 3600)]
    scout_jobs = sorted(scout_jobs, key=lambda j: j.get("started", 0), reverse=True)[:4]
    if not scout_jobs:
        return None
    views = [workers.view(j) for j in scout_jobs]
    scouts = [_scout(j) for j in scout_jobs]
    active_cnt = sum(1 for v in views if v["status"] in workers.ACTIVE)
    project = os.path.basename(root) or root
    goal = "; ".join(s["question"] for s in scouts if s.get("question"))[:500] or f"Разведка {project}"
    next_msg = (f"Разведка: работают {active_cnt} из {len(scouts)}." if active_cnt
                else "Разведка завершена. Дальше: plan_init.")
    syn_plan = {
        "status": "active",
        "hold": "",
        "items": [],
        "title": f"Разведка · {project}",
        "root": root,
    }
    snap = {
        "root": root,
        "project": project,
        "title": syn_plan["title"],
        "status": "active",
        "phase": "scout",
        "goal": goal,
        "updatedAt": core.now(),
        "done": 0,
        "total": 0,
        "hold": "",
        "isActive": active_cnt > 0,
        "items": [],
        "jobs": [{"id": v["job"], "item": "", "kind": v["kind"], "tier": v["tier"],
                  "model": v["model"] or "", "status": v["status"], "sec": v["sec"], "steps": v["steps"],
                  "ctxK": v["ctx"] // 1000, "cost": v["cost"], "last": v["last"][:120],
                  "isRunning": v["status"] in workers.ACTIVE, "report": v["report"][:1500],
                  "reason": v["reason"]} for v in views],
        "scouts": scouts,
        "next": next_msg,
    }
    return syn_plan, snap


def _push_hub_state(root: str, scout_ids: list[str] | None = None) -> bool:
    """Отправляет актуальный снимок плана (или Phase-1 разведки до plan_init) в Agent Hub без проброса ошибок."""
    try:
        plan = core.load(root, required=False)
        if plan is not None and plan.get("status") != "finished":
            if not hub.target(plan):
                return False
            return hub.notify(plan, snapshot(root))
        # До plan_init или поверх закрытого старого плана — шлём Phase-1 scout только для активной сессии Hub.
        if not hub.target(None):
            return False
        pair = _scout_event_pair(root, scout_ids=scout_ids)
        if pair is None:
            return False
        syn_plan, snap = pair
        return hub.notify(syn_plan, snap)
    except Exception:  # noqa: BLE001 — сбои сети/хаба не должны влиять на scout()/wait()
        return False


workers._HUB_TICK_HOOK = lambda r: _push_hub_state(r)


def _phase(plan: dict, jobs: list, scouts: list) -> str:
    """Фаза процесса для панели хаба: scout | plan | execute | review | docs | done."""
    status = plan.get("status")
    if status == "finished":
        return "done"
    if status == "docs_pending":
        return "docs"
    if status == "review_pending":
        return "review"
    items = plan.get("items") or []
    if not items and scouts:
        return "scout"
    if jobs or any(i.get("status") not in (None, "", "todo") or i.get("evidence") for i in items):
        return "execute"
    return "plan"


def _review_info(plan: dict, listed: list) -> dict | None:
    """Сводка приёмки ОТК по plan['review'] и телеметрии воркера."""
    rev = plan.get("review") or {}
    rounds = rev.get("rounds") or []
    pending_id = rev.get("job") or ""
    if not rev and not core.needs_review(plan) and plan.get("status") != "review_pending":
        return None
    last = rounds[-1] if rounds else {}
    job_id = pending_id or last.get("job") or ""
    job = next((j for j in listed if j.get("id") == job_id), None) if job_id else None
    view = workers.view(job) if job else {}
    verdict = last.get("verdict") or ("approved" if core.review_approved(plan) else "")
    if pending_id and (not job or job.get("status") in workers.ACTIVE):
        status = "running"
    elif core.review_approved(plan):
        status = "approved"
    elif core.review_stuck(plan):
        status = "rejected"
    elif verdict:
        status = verdict
    else:
        status = "pending"
    issues = []
    for iss in (last.get("issues") or [])[:50]:
        if not isinstance(iss, dict):
            continue
        one = {"severity": str(iss.get("severity") or "")[:100],
               "problem": str(iss.get("problem") or "")[:4000]}
        if iss.get("item_id"):
            one["itemId"] = str(iss["item_id"])[:200]
        if iss.get("file"):
            one["file"] = str(iss["file"])[:1000]
        if iss.get("line") not in (None, ""):
            line = iss["line"]
            one["line"] = line if (not isinstance(line, bool) and isinstance(line, (int, float))) else str(line)[:100]
        if iss.get("fix"):
            one["fix"] = str(iss["fix"])[:4000]
        issues.append(one)
    return {
        "status": status,
        "verdict": verdict,
        "tier": view.get("tier") or ("review" if job_id else ""),
        "model": view.get("model") or "",
        "attempts": len(rounds),
        "summary": (view.get("report") or "")[:1500],
        "issues": issues,
    }


def snapshot(project_dir: str) -> dict | None:
    """Снимок плана и воркеров для панели прогресса; None — плана нет."""
    try:
        root = core.project_root(project_dir)
        plan = core.load(root, required=False)
    except core.PlanError:
        return None
    if plan is None:
        return None
    now = time.time()
    waves = core.compute_waves(plan["items"]) if plan["items"] else {}
    listed = workers.list_jobs(root)
    jobs = [workers.view(j) for j in listed
            if j["status"] in workers.ACTIVE or now - j.get("ended", 0) < 120]
    active = {j["item"]: j["job"] for j in jobs if j["status"] in workers.ACTIVE and j["item"]}
    scouts = [_scout(j) for j in sorted(
        (j for j in listed if j["kind"] == "scout" and (j.get("ended") or now) >= now - 6 * 3600),
        key=lambda j: j.get("started", 0), reverse=True)[:4]]
    done = sum(i["status"] in core.CLOSED for i in plan["items"])
    snap = {"root": root, "project": plan["project"], "title": plan["title"], "status": plan["status"],
            "phase": _phase(plan, jobs, scouts),
            "goal": plan.get("goal") or "", "updatedAt": plan.get("updated_at") or "",
            "done": done, "total": len(plan["items"]), "hold": plan.get("hold") or "",
            "issue": (plan.get("plane") or {}).get("issue_key") or "",
            # хаб знает только master/test: «никуда» на доске — без пометки деплоя
            "deploy": (plan.get("deploy") or {}).get("target") if (plan.get("deploy") or {}).get("target") in (
                "master", "test") else "",
            "isActive": plan["status"] != "finished" or any(j["status"] in workers.ACTIVE for j in jobs),
            "items": [{"id": i["id"], "title": i["title"], "tier": i["tier"], "status": i["status"],
                       "wave": waves.get(i["id"], 0), "acceptance": i.get("acceptance") or "",
                       "files": i.get("files") or [], "dependsOn": list(i.get("depends_on") or []),
                       "verify": [core.check_label(c) for c in i.get("verify") or []],
                       **({"light": i["light"]} if i.get("light") else {}),
                       **({"evidence": _evidence(i)} if i.get("evidence") else {}),
                       **({"agent": active[i["id"]]} if i["id"] in active else {})} for i in plan["items"]],
            "jobs": [{"id": j["job"], "item": j["item"] or "", "kind": j["kind"], "tier": j["tier"],
                      "model": j["model"] or "", "status": j["status"], "sec": j["sec"], "steps": j["steps"],
                      "ctxK": j["ctx"] // 1000, "cost": j["cost"], "last": j["last"][:120],
                      "isRunning": j["status"] in workers.ACTIVE, "report": j["report"][:1500],
                      "reason": j["reason"]} for j in jobs],
            "scouts": scouts, "next": next_hint(root, plan)}
    review_info = _review_info(plan, listed)
    if review_info is not None:
        snap["review"] = review_info
    docs = [{"title": p.get("title") or "", "url": p.get("url") or "",
             "updatedAt": p.get("updatedAt") or p.get("ts") or ""}
            for p in core.docs_published(plan)]
    if docs:
        snap["docs"] = docs
    if plan["status"] == "finished" and plan.get("summary"):
        snap["summary"] = plan["summary"]
    if plan.get("report"):
        snap["report"] = plan["report"]
    return snap


def finish(project_dir: str, summary: str, user_approval: str | None = None, force: bool = False) -> str:
    root = core.project_root(project_dir)
    live = workers.active_jobs(root)
    if force:
        core.approval_quote(user_approval, "Закрыть план как есть (force)")
        for job in live:
            workers.kill(root, job, "план закрыт как есть")
    elif live:
        raise core.PlanError(f"Ещё работают воркеры ({len(live)}). Дождись plan_jobs(wait=true, mode=\"all\") или останови.")
    plan = core.finish(root, summary, user_approval, force)
    jobs = workers.list_jobs(root)
    notes = {}
    for j in jobs:
        if j.get("kind") == "item" and j.get("item_id"):
            text = (workers.view(j)["report"] or "").strip()
            if text:
                notes[str(j["item_id"])] = text if len(text) <= 2500 else text[:2500].rstrip() + "…"
    failed = core.write_report(root, notes)
    plan = core.load(root)
    flush_bg(root)
    hub.notify(plan, snapshot(root) if hub.target(plan) else None)
    for job in jobs:
        workers.cleanup_session(job)
    cost = sum(workers.view(j)["cost"] for j in workers.list_jobs(root))
    how = ("Закрыт как есть решением пользователя, проверки не гонялись." if force else
           ("Финальный прогон проверок прошёл." if core.recheckable(plan) else
            "Проверок в плане нет: пункты закрыты записью.")
           + (" Гейты сняты решением пользователя: " + "; ".join(plan["user_override"]["gates"]) + "."
              if plan.get("user_override") else ""))
    lines = [f"План «{plan['title']}» закрыт: {core.counts(plan)}. {how} Воркеры за план: ${round(cost, 3)}.",
             f"Отчёт: {core.pdir(root, plan['report'])} — дай пользователю ссылку на этот файл" if plan.get("report")
             else failed,
             plane.sync(root)]
    lines += deploy_after_finish(plan)
    return "\n".join(x for x in lines if x)


def deploy_after_finish(plan: dict) -> list[str]:
    """Что делать с результатом после закрытия: согласованное — выполнить, а не спрашивать заново."""
    d = plan.get("deploy") or {}
    target, acts = d.get("target"), d.get("actions") or []
    out = []
    if acts:
        out.append(f"Согласовано на задачу ({core.DEPLOY.get(target, target)}): {'; '.join(acts)} — выполни сейчас, "
                   "не переспрашивая, и отчитайся по факту.")
    elif target == "master":
        out.append("Деплой: в мастер, но действия выката в согласии не перечислены — спроси один раз весь остаток "
                   "(слить, выкатить) одним вопросом; впредь перечисляй их в plan_init(actions=[…]).")
    if target == "test":
        out.append("Деплой: для теста — в мастер не сливать, выкатывать только на тестовый стенд.")
    elif target == "none":
        out.append("Деплой: никуда — результат локальный, дай пользователю путь или ссылку.")
    if d.get("grant_id"):
        out.append(f"После согласованных действий закрой разрешение devopsmcp: grant_close({d['grant_id']}).")
    return out
