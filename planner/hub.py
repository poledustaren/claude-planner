"""События плана в Agent Hub: планер сам сообщает раннеру своего хоста, что с планом.

В сессии хаба раннер кладёт в окружение HUB2_PLAN_URL, HUB2_HOOK_TOKEN_FILE и HUB2_TASK (agent-hub-v2,
docs/API.md, «События планера»). По событию хаб ведёт задачу в Plane: пауза → «На уточнении», план
закрыт → «В проверке», прогресс пунктов виден на карточке.

Сессия вне хаба (обычный терминал, IDE) тоже видна на доске, если на хосте есть раннер (~/.hub2):
событие уходит по id задачи Plane, которую ведёт план, с блоком external — хаб показывает такую
сессию карточкой, но не запускает и не останавливает её. Доставка — по возможности: сбой инструмент
планера не ломает.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import urllib.error
import urllib.request

from . import core

ENV_URL, ENV_TOKEN_FILE, ENV_TASK = "HUB2_PLAN_URL", "HUB2_HOOK_TOKEN_FILE", "HUB2_TASK"
HUB_CONFIG = "~/.hub2/config.json"
OWNERS_DIR = "~/.cache/claude-planner/owners"  # хук track пишет сюда, какая сессия ведёт план папки
LOG_PATH = "~/.cache/claude-planner/server.log"
PHASES = ("busy", "idle", "ended")
TIMEOUT = 2


def _clip(val, limit: int) -> str:
    if val is None:
        return ""
    s = str(val)
    return s if len(s) <= limit else s[:limit]


def _num(val, default=0):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return default
    return val if math.isfinite(val) else default


def _log_http_error(url: str, task: str, status: int, body: str) -> None:
    try:
        path = os.path.expanduser(LOG_PATH)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        snippet = " ".join(body.split())[:500]
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{core.now()} hub.notify HTTP {status} task={task} url={url} body={snippet}\n")
    except OSError:
        pass


def _token(path: str) -> str:
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _hub_session() -> tuple[str, str, str] | None:
    """(url, токен, задача) сессии, запущенной хабом, или None."""
    url, task = os.environ.get(ENV_URL, "").strip(), os.environ.get(ENV_TASK, "").strip()
    token_file = os.environ.get(ENV_TOKEN_FILE, "").strip()
    if not (url.startswith("http://") and task and token_file):
        return None
    token = _token(token_file)
    return (url, token, task) if token else None


def _local_runner() -> tuple[str, str] | None:
    """(url, файл токена) раннера хаба на этом хосте по ~/.hub2/config.json; None — хаба здесь нет."""
    try:
        with open(os.path.expanduser(HUB_CONFIG), encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(cfg, dict):
        return None
    try:
        port = int(cfg.get("port") or 7920)
    except (TypeError, ValueError):
        port = 7920
    binds = [str(b) for b in cfg.get("bind") or [] if b] if isinstance(cfg.get("bind"), list) else []
    host = "127.0.0.1" if not binds or "127.0.0.1" in binds or "0.0.0.0" in binds else binds[0]
    hub_dir = os.path.expanduser(str(cfg.get("hubDir") or os.path.dirname(HUB_CONFIG)))
    return f"http://{host}:{port}/api/runner/plan", os.path.join(hub_dir, "hook-token")


def external(plan: dict | None) -> bool:
    """План ведёт сессия вне хаба: событие пойдёт с блоком external."""
    return _hub_session() is None and not os.environ.get(ENV_TASK, "").strip() and bool(plan)


def target(plan: dict | None = None) -> tuple[str, str, str] | None:
    """(url, токен, задача): сессия хаба — из окружения; вне хаба — раннер этого хоста и задача Plane плана."""
    inner = _hub_session()
    if inner is not None or not external(plan):
        return inner
    issue = str(((plan or {}).get("plane") or {}).get("issue_id") or "").strip()
    runner = _local_runner() if issue else None
    if runner is None:
        return None
    token = _token(runner[1])
    return (runner[0], token, issue) if token else None


def owner_path(root: str) -> str:
    digest = hashlib.sha1(os.path.realpath(root).encode()).hexdigest()[:16]
    return os.path.join(os.path.expanduser(OWNERS_DIR), digest + ".json")


def _owner(plan: dict) -> dict:
    """Сессия Claude, которая ведёт план: записана хуком track; чужая запись (другой план) не годится."""
    try:
        with open(owner_path(plan.get("root") or ""), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("plan") == plan.get("created_at") else {}


def _external(plan: dict, phase: str | None) -> dict:
    owner, info = _owner(plan), plan.get("plane") or {}
    resolved = ("ended" if plan.get("status") == "finished" and phase != "busy"
                else phase if phase in PHASES
                else "idle" if plan.get("hold") else "busy")
    out = {"agent": "claude", "cwd": _clip(plan.get("root") or "", 4096),
           "label": _clip(info.get("issue_key") or plan.get("project") or os.path.basename(plan.get("root") or ""), 100),
           "phase": resolved}
    if owner.get("session_id"):
        out["sessionId"] = _clip(owner["session_id"], 200)
    if owner.get("transcript_path"):
        out["transcriptPath"] = _clip(owner["transcript_path"], 4096)
    return out


def _format_evidence(ev: dict) -> dict:
    out: dict = {"passed": bool(ev.get("passed"))}
    if ev.get("label") is not None:
        out["label"] = _clip(ev["label"], 500)
    if ev.get("note") not in (None, ""):
        out["note"] = _clip(ev["note"], 4000)
    if ev.get("at") not in (None, ""):
        out["at"] = _clip(ev["at"], 100)
    return out


def _format_check(c: dict) -> dict:
    one: dict = {}
    if c.get("kind") not in (None, ""):
        one["kind"] = _clip(c["kind"], 100)
    if c.get("name") not in (None, ""):
        one["name"] = _clip(c["name"], 200)
    if c.get("cmd") not in (None, ""):
        one["cmd"] = _clip(c["cmd"], 2000)
    if isinstance(c.get("passed"), bool):
        one["passed"] = c["passed"]
    if c.get("output") not in (None, ""):
        one["output"] = _clip(c["output"], 4000)
    if c.get("note") not in (None, ""):
        one["note"] = _clip(c["note"], 4000)
    if c.get("at") not in (None, ""):
        one["at"] = _clip(c["at"], 100)
    return one


def _format_review_issue(iss):
    if isinstance(iss, str):
        return _clip(iss, 4000)
    if not isinstance(iss, dict):
        return _clip(iss, 4000)
    one: dict = {}
    if "severity" in iss and iss.get("severity") is not None:
        one["severity"] = _clip(iss["severity"], 100)
    item_id = iss.get("itemId") if iss.get("itemId") not in (None, "") else iss.get("item_id")
    if item_id not in (None, ""):
        one["itemId"] = _clip(item_id, 200)
    if iss.get("file") not in (None, ""):
        one["file"] = _clip(iss["file"], 1000)
    line = iss.get("line")
    if line not in (None, ""):
        if not isinstance(line, bool) and isinstance(line, (int, float)) and math.isfinite(line):
            one["line"] = line
        else:
            one["line"] = _clip(line, 100)
    if "problem" in iss and iss.get("problem") is not None:
        one["problem"] = _clip(iss["problem"], 4000)
    if iss.get("fix") not in (None, ""):
        one["fix"] = _clip(iss["fix"], 4000)
    return one


def _snap_phase(snap: dict) -> str:
    """Резервное вычисление фазы процесса по полям снимка, если phase не передан явно."""
    status = snap.get("status")
    if not status:
        return ""
    if status == "finished":
        return "done"
    if status == "docs_pending":
        return "docs"
    if status == "review_pending":
        return "review"
    items = snap.get("items") or []
    if not items and (snap.get("scouts") or []):
        return "scout"
    if (snap.get("jobs") or []) or any(
        i.get("status") not in (None, "", "todo") or i.get("evidence") for i in items
    ):
        return "execute"
    return "plan"


def _details(snap: dict) -> dict:
    """Структура процесса из snapshot(): пункты, воркеры, брифы разведки (строго по PlanDetailsSchema)."""
    out = {"goal": _clip(snap.get("goal") or "", 4000),
           "next": _clip(snap.get("next") or "", 4000),
           "updatedAt": _clip(snap.get("updatedAt") or "", 100)}
    phase = snap.get("phase") or _snap_phase(snap)
    if phase:
        out["phase"] = _clip(phase, 100)
    if snap.get("workerMode"):
        out["workerMode"] = _clip(snap["workerMode"], 100)
    if snap.get("root"):
        out["planDir"] = _clip(core.pdir(snap["root"]), 4096)  # хаб показывает файлы плана во вкладке «Артефакты»
    if snap.get("summary"):
        out["summary"] = _clip(snap["summary"], 20_000)
    if snap.get("deploy"):
        out["deploy"] = _clip(snap["deploy"], 100)
    if snap.get("report"):
        out["report"] = _clip(snap["report"], 300)
    items = []
    for i in (snap.get("items") or [])[:60]:
        if not isinstance(i, dict):
            continue
        one = {"id": _clip(i.get("id") or "", 200),
               "title": _clip(i.get("title") or "", 500),
               "status": _clip(i.get("status") or "", 100),
               "tier": _clip(i.get("tier") or "", 100),
               "wave": _num(i.get("wave"), 0),
               "acceptance": _clip(i.get("acceptance") or "", 4000),
               "files": [_clip(f, 1000) for f in (i.get("files") or [])[:100]],
               "dependsOn": [_clip(d, 200) for d in (i.get("dependsOn") or [])[:60]]}
        if "verify" in i:
            one["verify"] = [_clip(v, 2000) for v in (i.get("verify") or [])[:30]]
        if i.get("context"):
            one["context"] = _clip(i["context"], 8000)
        if isinstance(i.get("checks"), list):
            one["checks"] = [_format_check(c) for c in i["checks"][:30] if isinstance(c, dict)]
        if i.get("jobId"):
            one["jobId"] = _clip(i["jobId"], 200)
        if i.get("light"):
            one["light"] = _clip(i["light"], 100)
        if isinstance(i.get("evidence"), dict):
            one["evidence"] = _format_evidence(i["evidence"])
        if i.get("agent"):
            one["agent"] = _clip(i["agent"], 200)
        items.append(one)
    out["items"] = items
    jobs = []
    for j in (snap.get("jobs") or [])[:24]:
        if not isinstance(j, dict):
            continue
        one = {"id": _clip(j.get("id") or j.get("job") or "", 200),
               "item": _clip(j.get("item") or "", 200),
               "kind": _clip(j.get("kind") or "", 100),
               "tier": _clip(j.get("tier") or "", 100),
               "model": _clip(j.get("model") or "", 200),
               "status": _clip(j.get("status") or "", 100),
               "running": bool(j.get("running", j.get("isRunning"))),
               "sec": _num(j.get("sec"), 0),
               "steps": _num(j.get("steps"), 0),
               "cost": _num(j.get("cost"), 0),
               "last": _clip(j.get("last") or "", 160)}
        if j.get("toolCalls") is not None:
            one["toolCalls"] = _num(j["toolCalls"], 0)
        if isinstance(j.get("tokens"), dict):
            tok = j["tokens"]
            t_out = {"in": _num(tok.get("in"), 0), "out": _num(tok.get("out"), 0)}
            if tok.get("cache") is not None:
                t_out["cache"] = _num(tok["cache"], 0)
            one["tokens"] = t_out
        if isinstance(j.get("touchedFiles"), list):
            one["touchedFiles"] = [_clip(f, 1000) for f in j["touchedFiles"][:100]]
        if j.get("report"):
            one["report"] = _clip(j["report"], 1500)
        if j.get("reason"):
            one["reason"] = _clip(j["reason"], 4000)
        jobs.append(one)
    out["jobs"] = jobs
    scouts = []
    for s in (snap.get("scouts") or [])[:4]:
        if not isinstance(s, dict):
            continue
        one = {"id": _clip(s.get("id") or "", 200),
               "question": _clip(s.get("question") or "", 300),
               "model": _clip(s.get("model") or "", 200),
               "status": _clip(s.get("status") or "", 100),
               "sec": _num(s.get("sec"), 0)}
        if s.get("tier"):
            one["tier"] = _clip(s["tier"], 100)
        if s.get("steps") is not None:
            one["steps"] = _num(s["steps"], 0)
        if s.get("brief"):
            one["brief"] = _clip(s["brief"], 1500)
        scouts.append(one)
    out["scouts"] = scouts
    if isinstance(snap.get("review"), dict):
        rev = snap["review"]
        out["review"] = {
            "status": _clip(rev.get("status") or "", 100),
            "verdict": _clip(rev.get("verdict") or "", 100),
            "tier": _clip(rev.get("tier") or "", 100),
            "model": _clip(rev.get("model") or "", 200),
            "attempts": int(_num(rev.get("attempts"), 0)),
            "summary": _clip(rev.get("summary") or "", 1500),
            "issues": [_format_review_issue(iss) for iss in (rev.get("issues") or [])[:50]],
        }
    if isinstance(snap.get("docs"), list):
        docs = [
            {"title": _clip(d.get("title") or "", 500),
             "url": _clip(d.get("url") or "", 2000),
             "updatedAt": _clip(d.get("updatedAt") or d.get("ts") or "", 100)}
            for d in snap["docs"][:20] if isinstance(d, dict)
        ]
        if docs:
            out["docs"] = docs
    return out


def event(plan: dict, details: dict | None = None, phase: str | None = None) -> dict:
    items = plan.get("items") or []
    body = {"status": _clip(plan.get("status") or "active", 100),
            "hold": _clip(plan.get("hold") or "", 4000),
            "done": sum(i["status"] in core.CLOSED for i in items),
            "total": len(items),
            "title": _clip(plan.get("title") or "", 500)}
    if details is not None:
        body["details"] = _details(details)
    if external(plan):
        body["external"] = _external(plan, phase)
    return body


def notify(plan: dict | None, details: dict | None = None, phase: str | None = None) -> bool:
    """Сообщить хабу состояние плана. True — событие принято. phase — фаза сессии вне хаба (хуки)."""
    dest = target(plan) if plan else None
    if dest is None:
        return False
    url, token, task = dest
    body = json.dumps(event(plan, details, phase), ensure_ascii=False).encode()
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Authorization": f"Bearer {token}", "X-Hub2-Task": task,
                                          "Content-Type": "application/json"})
    try:
        # Раннер всегда на этом же хосте: прокси из окружения сессии не нужен и только мешает.
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=TIMEOUT) as resp:
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(2048) or b""
            resp_body = raw.decode("utf-8", errors="replace")
        except OSError:
            resp_body = ""
        finally:
            exc.close()
        _log_http_error(url, task, exc.code, resp_body)
        return False
    except (OSError, ValueError):
        return False
