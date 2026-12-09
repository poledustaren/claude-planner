#!/usr/bin/env python3
"""MCP-сервер planner: JSON-RPC 2.0 поверх stdio, только стандартная библиотека.

Каждый вызов инструмента обрабатывается в своём потоке, чтобы долгое ожидание воркеров
(plan_run / plan_jobs / plan_review с wait=true) не блокировало остальные вызовы.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

from planner import core, flow  # noqa: E402

VERSION = "1.4.0"
_PKG_DIR = os.path.dirname(os.path.realpath(__file__))
_REPO_DIR = os.path.dirname(_PKG_DIR)


def _code_mtime() -> float:
    best = 0.0
    try:
        for name in os.listdir(_PKG_DIR):
            if name.endswith(".py"):
                try:
                    best = max(best, os.path.getmtime(os.path.join(_PKG_DIR, name)))
                except OSError:
                    pass
    except OSError:
        pass
    return best


def _git_sha() -> str:
    try:
        res = subprocess.run(["git", "-C", _REPO_DIR, "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=2)
        return res.stdout.strip() if res.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


_LOADED_MTIME = _code_mtime()
_LOADED_SHA = _git_sha()
_LOADED_AT = core.now()
_STALE_LOGGED = False


def code_info() -> dict:
    disk_mtime = _code_mtime()
    return {
        "version": VERSION,
        "codeSha": _LOADED_SHA,
        "loadedMtime": round(_LOADED_MTIME, 3),
        "diskMtime": round(disk_mtime, 3),
        "loadedAt": _LOADED_AT,
        "pid": os.getpid(),
        "stale": disk_mtime > _LOADED_MTIME + 0.001,
    }


def stale_code_warning() -> str:
    global _STALE_LOGGED
    disk_mtime = _code_mtime()
    if disk_mtime <= _LOADED_MTIME + 0.001:
        return ""
    msg = (f"⚠ MCP-сервер planner (PID {os.getpid()}, sha={_LOADED_SHA or '?'}, загружен {_LOADED_AT[:19]}) "
           f"устарел: файлы planner/*.py на диске новее ({round(disk_mtime, 1)} > {round(_LOADED_MTIME, 1)}) — "
           "перезапусти MCP-сессию.")
    if not _STALE_LOGGED:
        _STALE_LOGGED = True
        log_error(msg)
    return msg
DIRP = {"type": "string", "description": "Абсолютный путь к папке проекта"}
IDS = {"type": "array", "items": {"type": "string"}}
DEPLOY_PROPS = {
    "deploy": {"type": "string", "enum": list(core.DEPLOY),
               "description": "master | test — спроси до plan_init одним вопросом с actions; none — результат локальный"},
    "deploy_quote": {"type": "string", "description": "Ответ пользователя дословно"},
    "actions": {"type": "array", "items": {"type": "string"},
                "description": "Согласованные действия: без переспроса"},
}
ITEM = {
    "type": "object", "required": ["title"],
    "properties": {
        "title": {"type": "string"},
        "acceptance": {"type": "string", "description": "Наблюдаемый результат, по которому видно, что сделано"},
        "verify": {"type": "array", "description": "Детерминированные проверки: строка-команда или объект "
                   "{type:cmd,cmd,timeout?,contains?} | {type:node,server,cmd,contains?} — на узле через devopsmcp-ro | "
                   "{type:file_contains,path,pattern} | "
                   "{type:file_exists,paths} | {type:http,url,expect_status?,contains?}", "items": {}},
        "tier": {"type": "string", "enum": list(core.TIERS),
                 "description": "main — сам; code-mini Haiku; code-low Sonnet/low (по умолчанию); code Sonnet/medium; "
                                "code-high Sonnet/high; code-max Opus; agent — субагент"},
        "agent": {"type": "string", "description": "subagent_type для tier agent"},
        "files": {"type": "array", "items": {"type": "string"},
                  "description": "Пути от корня проекта, которые правит пункт; создаваемые — new:путь"},
        "depends_on": IDS,
        "light": {"type": "string", "enum": list(core.LIGHT),
                  "description": "Без verify, закрывается plan_verify(note): отладка, эксперимент, не код, мелочь, "
                                 "доделка. Только main"},
        "context": {"type": "string", "description": "Ориентиры для воркера: path/file.py:L10-L80 (срез будет "
                    "вшит в его промпт), имена символов, ограничения"},
    },
}


def tool(name: str, desc: str, props: dict, required: list[str]) -> dict:
    return {"name": name, "description": desc,
            "inputSchema": {"type": "object", "properties": props, "required": required}}


TOOLS = [
    tool("plan_scout", "Разведка до плана: 1–4 разведчика на Haiku (только чтение) отвечают на вопросы по коду: "
         "file:line, устройство, что менять и чем проверять.",
         {"project_dir": DIRP, "questions": {"type": "array", "items": {"type": "string"},
                                             "description": "По одному конкретному вопросу на подсистему"},
          "wait": {"type": "boolean", "default": True}, "timeout": {"type": "integer", "default": 300}},
         ["project_dir", "questions"]),
    tool("plan_init", "Создать план: без него хук не даст править файлы проекта. Мелочь — пункты light (без Plane, "
         "вики, приёмки); иначе пункты с verify, приёмка от 4 пунктов.",
         {"project_dir": DIRP, "title": {"type": "string"},
          "goal": {"type": "string", "description": "Результат для пользователя"},
          "items": {"type": "array", "items": ITEM},
          "review": {"description": "\"auto\" | true | false", "default": "auto"},
          "docs": {"description": "Вики: \"auto\" — от 4 пунктов | true — меняется запуск, контракт, схема | "
                                  "false — багфикс, рефакторинг", "default": "auto"},
          "stack": {"type": "string", "description": "Паспорт в Plane: стек"},
          "features": {"type": "string", "description": "Паспорт: назначение"},
          "deploy_rules": {"type": "string", "description": "Паспорт: деплой и проверка"},
          "links": {"type": "string", "description": "Паспорт: репозиторий, стенды"},
          "plane_project": {"type": "string", "description": "Проект Plane, если правило по папке ошибается"},
          **DEPLOY_PROPS},
         ["project_dir", "title", "goal", "items"]),
    tool("plan_update", "Изменить план: add — новые пункты; update — поля пункта по id (reopen:true — переоткрыть "
         "закрытый); title, goal; remove — удалить (с user_approval); hold — пауза, ждём пользователя (\"\" снимает); "
         "actions + deploy_quote — дописать согласие; grant_id — разрешение devopsmcp.",
         {"project_dir": DIRP,
          "add": {"type": "array", "items": {"type": "object"}, "description": "Пункты, как items в plan_init"},
          "update": {"type": "array", "items": {"type": "object"},
                     "description": "{id, …поля пункта}; дать verify пункту light — он станет обычным"},
          "hold": {"type": "string"},
          "branch": {"type": "string", "description": "Перенести план в текущую ветку git"},
          "title": {"type": "string"}, "goal": {"type": "string"},
          "remove": IDS, "user_approval": {"type": "string", "description": "Цитата согласия пользователя (для remove)"},
          "grant_id": {"type": "integer"}, **DEPLOY_PROPS},
         ["project_dir"]),
    tool("plan_run", "Двигать план: стартует готовые пункты (воркеры — параллельно; main — тебе; agent — задания "
         "субагентам, запусти одним сообщением), при wait ждёт первого завершившегося воркера. Надзиратель проверяет "
         "пункт и при провале раз возвращает лог воркеру. Вызывай в цикле, пока план active.",
         {"project_dir": DIRP, "item_ids": {**IDS, "description": "Явный список; по умолчанию — все готовые"},
          "wait": {"type": "boolean", "description": "По умолчанию ждёт, если у тебя нет своих main в работе"},
          "timeout": {"type": "integer", "default": 600},
          "fresh": {"type": "boolean", "description": "Упавший пункт начать с нуля, а не дорабатывать в той же сессии"}},
         ["project_dir"]),
    tool("plan_jobs", "Состояние воркеров (шаги, контекст, стоимость, последнее действие); wait ждёт завершения: "
         "mode any — первого, all — всех.",
         {"project_dir": DIRP, "wait": {"type": "boolean", "default": False},
          "mode": {"type": "string", "enum": ["any", "all"], "default": "any"},
          "timeout": {"type": "integer", "default": 600}}, ["project_dir"]),
    tool("plan_worker", "Управление воркером по id задания или id пункта: inspect — телеметрия и последние шаги; "
         "logs — отчёт и траектория; kill; retry — заново (hint — в контекст пункта); steer — продолжить ту же "
         "сессию с поправкой hint.",
         {"project_dir": DIRP, "action": {"type": "string", "enum": ["inspect", "logs", "kill", "retry", "steer"]},
          "id": {"type": "string"}, "hint": {"type": "string"}, "full": {"type": "boolean"}},
         ["project_dir", "action", "id"]),
    tool("plan_verify", "Прогнать проверки пунктов, которые делал ты сам (main) или которые упали. Единственный "
         "путь пункта в done; пункты воркеров проверяет надзиратель.",
         {"project_dir": DIRP, "item_ids": IDS,
          "note": {"type": "string", "description": "Что сделал и зачем — попадёт в отчёт; для light обязателен"}}, ["project_dir"]),
    tool("plan_skip", "Закрыть пункты без проверки, только с дословной цитатой согласия пользователя: "
         "outcome=skipped — не делаем; done — результат принят как есть (проверка устарела, сделано иначе).",
         {"project_dir": DIRP, "item_id": {"type": "string"}, "item_ids": IDS, "reason": {"type": "string"},
          "outcome": {"type": "string", "enum": ["skipped", "done"], "default": "skipped"},
          "user_approval": {"type": "string"}}, ["project_dir", "reason", "user_approval"]),
    tool("plan_show", "План со статусами и следующим шагом; с item_id — детали пункта и история проверок. "
         "После компактации состояние бери отсюда.",
         {"project_dir": DIRP, "item_id": {"type": "string"}}, ["project_dir"]),
    tool("plan_review", "Приёмка закрытого плана независимым приёмщиком (только чтение): заново гоняет проверки, "
         "затем проверяет дифф по существу. Отклоняет только блокерами с file:line. Не больше 3 раундов.",
         {"project_dir": DIRP, "wait": {"type": "boolean", "default": True},
          "timeout": {"type": "integer", "default": 900},
          "notes": {"type": "string", "description": "Пояснения приёмщику, в т.ч. возражения на прошлые блокеры"},
          "screenshots": {"type": "array", "items": {"type": "string"},
                          "description": "Пути к скриншотам для задач с интерфейсом"}}, ["project_dir"]),
    tool("wiki_pages", "Страницы проекта в Outline: что уже задокументировано. Нужен, только если пишешь страницу сам.",
         {"project_dir": DIRP, "include_text": {"type": "boolean", "description": "Вернуть и текст страниц"}},
         ["project_dir"]),
    tool("wiki_publish", "Опубликовать документацию в Outline после закрытия пунктов. Без markdown страницу пишет "
         "воркер Haiku по плану, диффу и notes; вернётся ссылка и оглавление.",
         {"project_dir": DIRP, "title": {"type": "string"},
          "notes": {"type": "string", "description": "3–6 строк: решения и грабли из разговора, которых нет в плане"},
          "markdown": {"type": "string", "description": "Готовый текст, если пишешь сам"},
          "mode": {"type": "string", "enum": ["upsert", "append"], "default": "upsert"},
          "parent_title": {"type": "string", "description": "Раздел проекта, под который положить страницу"}},
         ["project_dir", "title"]),
    tool("plan_finish", "Закрыть план: финальный прогон проверок, задача Plane → «В проверке». Требует приёмки и "
         "свежей вики. С user_approval (цитата пользователя) — без них; с force=true — как есть: открытые "
         "пункты → skipped, проверки не гоняются.",
         {"project_dir": DIRP, "summary": {"type": "string", "description": "Что сделано и чем подтверждено"},
          "user_approval": {"type": "string"}, "force": {"type": "boolean"}},
         ["project_dir", "summary"]),
]

_out_lock = threading.Lock()


def send(msg: dict) -> None:
    with _out_lock:
        sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def log_error(text: str) -> None:
    try:
        path = os.path.expanduser("~/.cache/claude-planner/server.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{core.now()} {text}\n")
    except OSError:
        pass


def dispatch(name: str, a: dict, progress) -> str:
    d = a.get("project_dir")
    if name == "plan_scout":
        return flow.scout(d, a.get("questions"), a.get("wait", True), int(a.get("timeout", 300)), progress)
    if name == "plan_init":
        return flow.init(d, a.get("title"), a.get("goal"), a.get("items"), a.get("review", "auto"), "auto",
                         {k: a.get(k) for k in ("stack", "features", "deploy_rules", "links", "plane_project")},
                         a.get("docs", "auto"), a.get("deploy"), a.get("deploy_quote"), a.get("actions"),
                         a.get("grant_id"))
    if name == "plan_update":
        return flow.update(d, a.get("add"), a.get("update"), a.get("hold"), a.get("title"), a.get("goal"),
                           a.get("remove"), a.get("user_approval"), a.get("branch"), a.get("deploy"),
                           a.get("deploy_quote"), a.get("actions"), a.get("grant_id"))
    if name == "plan_run":
        return flow.run(d, a.get("item_ids"), a.get("wait"), int(a.get("timeout", 600)), bool(a.get("fresh")), progress)
    if name == "plan_jobs":
        return flow.jobs(d, bool(a.get("wait")), a.get("mode", "any"), int(a.get("timeout", 600)), progress)
    if name == "plan_worker":
        return flow.worker_ctl(d, a.get("action"), a.get("id"), a.get("hint"), bool(a.get("full")))
    if name == "plan_verify":
        return flow.verify(d, a.get("item_ids"), a.get("note"))
    if name == "plan_skip":
        return flow.skip(d, a.get("item_id"), a.get("reason"), a.get("user_approval"), a.get("item_ids"),
                         a.get("outcome") or "skipped")
    if name == "plan_show":
        return flow.show(d, a.get("item_id"))
    if name == "plan_review":
        return flow.review(d, a.get("wait", True), int(a.get("timeout", 900)), a.get("notes"), a.get("screenshots"), progress)
    if name == "wiki_pages":
        return flow.wiki_pages(d, bool(a.get("include_text")))
    if name == "wiki_publish":
        return flow.wiki_publish(d, a.get("title"), a.get("markdown"), a.get("mode", "upsert"), a.get("parent_title"),
                                 a.get("notes"), int(a.get("timeout", 600)), progress)
    if name == "plan_finish":
        return flow.finish(d, a.get("summary"), a.get("user_approval"), bool(a.get("force")))
    raise core.PlanError(f"Инструмента {name!r} нет.")


def call_tool(req_id, params: dict) -> None:
    name, args = params.get("name"), params.get("arguments") or {}
    token = (params.get("_meta") or {}).get("progressToken")

    def progress(done, total, message):
        if token is not None:
            send({"jsonrpc": "2.0", "method": "notifications/progress",
                  "params": {"progressToken": token, "progress": done, "total": total, "message": message}})

    try:
        text, is_error = dispatch(name, args, progress), False
    except core.PlanError as exc:
        text, is_error = str(exc), True
    except Exception as exc:  # noqa: BLE001 — сервер не должен падать от одного вызова
        log_error(f"{name}: {traceback.format_exc()}")
        text, is_error = f"Внутренняя ошибка planner ({type(exc).__name__}: {exc}). Лог: ~/.cache/claude-planner/server.log", True
    warn = stale_code_warning()
    if warn:
        text = f"{text}\n\n{warn}" if text else warn
    send({"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": text}], "isError": is_error}})


def handle(msg: dict) -> None:
    method, req_id = msg.get("method"), msg.get("id")
    if method == "initialize":
        proto = (msg.get("params") or {}).get("protocolVersion") or "2024-11-05"
        info = code_info()
        send({"jsonrpc": "2.0", "id": req_id, "result": {
            "protocolVersion": proto, "capabilities": {"tools": {}},
            "serverInfo": {"name": "planner", "version": VERSION,
                           "codeSha": info["codeSha"], "loadedMtime": info["loadedMtime"],
                           "loadedAt": info["loadedAt"], "pid": info["pid"]},
            "instructions": "Планер с доказательной приёмкой и воркерами Claude. Протокол — скилл planner. "
                            "Цикл: plan_scout? → plan_init → plan_run (в цикле) → plan_verify (main) → "
                            "plan_review → wiki_publish → plan_finish. Состояние после компактации — plan_show."}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
    elif method == "tools/call":
        threading.Thread(target=call_tool, args=(req_id, msg.get("params") or {}), daemon=True).start()
    elif method == "ping":
        send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    elif req_id is not None:
        send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Метод {method} не поддерживается"}})


def main() -> int:
    flow.ASYNC_BG = True
    pending: list[threading.Thread] = []
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Битый JSON"}})
            continue
        before = set(threading.enumerate())
        handle(msg)
        pending += [t for t in threading.enumerate() if t not in before]
    for t in pending:  # stdin закрыт: дать вызовам дописать ответы
        t.join(timeout=30)
    flow.flush_bg()
    return 0


if __name__ == "__main__":
    sys.exit(main())
