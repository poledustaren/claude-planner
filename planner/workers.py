"""Воркеры: облегчённые headless-сессии `claude -p` под надзором отдельного процесса.

Воркер стартует без пользовательских настроек, MCP и CLAUDE.md (≈5k токенов контекста
вместо ≈47k у обычного субагента). Тир задаёт модель, effort и права:
scout — Haiku, только чтение; code-mini — Haiku с правкой (механика); code-low/code/code-high — Sonnet с правкой;
code-max — Opus с правкой для самых сложных пунктов;
review — приёмщик; docs — Haiku, пишет страницу документации.
Каждый запуск — каталог <root>/.cplan/jobs/<job_id>/ с job.json и stream.jsonl.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid

from . import core

CONFIG_FILE = "~/.config/claude-planner/config.json"
MAX_PARALLEL = 6
MAX_FIX_ROUNDS = 1
DEFAULT_TIERS = {
    "scout": {"model": "haiku", "effort": None, "mode": "read", "timeout": 300, "budget": 0.25},
    "code-mini": {"model": "haiku", "effort": None, "mode": "edit", "timeout": 600, "budget": 0.35},
    "code-low": {"model": "sonnet", "effort": "low", "mode": "edit", "timeout": 900, "budget": 0.60},
    "code": {"model": "sonnet", "effort": "medium", "mode": "edit", "timeout": 1500, "budget": 1.50},
    "code-high": {"model": "sonnet", "effort": "high", "mode": "edit", "timeout": 2400, "budget": 3.00},
    "code-max": {"model": "opus", "effort": "medium", "mode": "edit", "timeout": 2400, "budget": 5.00},
    "review": {"model": "opus", "effort": "medium", "mode": "read", "timeout": 900, "budget": 1.50},
    "docs": {"model": "haiku", "effort": None, "mode": "read", "timeout": 600, "budget": 0.30},
}
EPHEMERAL_KINDS = ("scout", "review", "docs")
ACTIVE = ("QUEUED", "RUNNING", "VERIFYING", "VERIFY_WAIT")
EDITING = ("QUEUED", "RUNNING")
READ_GIT_SUBS = ("log", "diff", "show", "status", "blame", "ls-files", "grep",
                 "rev-parse", "merge-base", "branch --show-current", "branch -a")
READ_BASH = ("rg", "fd", "ls", "wc", "bat", "cat", "head", "tail", "sed -n", "tree", "stat", "file", "jq",
             "dirname", "basename", "realpath", "ast-grep", "codegraph",
             *(f"git {sub}" for sub in READ_GIT_SUBS))
READ_BASH_GIT_C = tuple(pat for sub in READ_GIT_SUBS for pat in (f"git -C * {sub}", f"git -C * {sub} *"))
READ_MUTATING_GIT_SUBS = ("commit", "push", "reset", "checkout", "switch", "restore", "clean",
                          "rebase", "merge", "add", "rm", "stash", "worktree", "tag",
                          "branch -d", "branch -D", "branch -m", "branch -M", "branch --delete")
READ_DENY_BASH = (
    *(f"git {sub}:*" for sub in READ_MUTATING_GIT_SUBS),
    *(pat for sub in READ_MUTATING_GIT_SUBS for pat in (f"git -C * {sub}", f"git -C * {sub} *")),
)
DENY_BASH = ("git commit", "git push", "git reset", "git checkout", "git switch", "git worktree",
             "git branch -d", "git branch -D", "git branch -m", "git branch -M", "git branch -c", "git branch -C",
             "git branch --delete", "git branch --move", "git branch --copy",
             "git restore", "git stash push", "git stash pop", "git stash apply", "git stash drop",
             "git stash clear", "git stash save", "git clean",
             "git rebase", "git merge", "sudo", "ssh", "scp", "rsync", "systemctl", "kubectl",
             "docker push", "docker rm", "docker rmi", "docker stop", "docker kill", "docker system",
             "docker compose up", "docker compose down", "docker compose restart",
             "pip install", "npm install", "apt", "pkill", "killall")
ANTHROPIC_OVERRIDE_ENV = ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL")
HUB_SCRUB_ENV = ("HUB2_TASK", "HUB2_PLAN_URL", "HUB2_HOOK_TOKEN_FILE")
SCRUB_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
             "CLAUDE_PID", "CLAUDE_JOB_DIR", "CLAUDE_EFFORT", "CLAUDE_CODE_MESSAGING_SOCKET",
             "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_EXECPATH",
             "CLAUDE_CODE_PLUGIN_DIRS",  # чтобы панель прогресса не грузилась в воркеров
             *HUB_SCRUB_ENV,             # чтобы дочерние воркеры не угоняли сессию Agent Hub родителя
             *ANTHROPIC_OVERRIDE_ENV)    # чтобы прокси/сторонние профили не перехватывали модель тихо
# Оценочные тарифы USD за 1M токенов (input, output, cache_write, cache_read) для фолбэк-учёта при таймауте/kill.
MODEL_PRICING = {
    "haiku": (1.0, 5.0, 1.25, 0.10),
    "sonnet": (3.0, 15.0, 3.75, 0.30),
    "opus": (15.0, 75.0, 18.75, 1.50),
}

COMMON_RULES = (
    "Локализуй до чтения: rg -n, затем Read с offset/limit. Файл длиннее 400 строк целиком не читай. "
    "Пути, символы, флаги не выдумывай — подсматривай в файлах и выводе команд. "
    "Независимые вызовы инструментов делай пачкой в одном шаге. Вопросы пользователю и субагенты недоступны."
)
READ_BASH_RULE = (
    " В Bash запускай по одной чистой команде без cd &&, ;, for и пайпов (иначе dontAsk отклонит); "
    "поиск и чтение делай инструментами Grep/Glob/Read."
)
SYS_SCOUT = (
    "Ты разведчик кода в проекте {root}. Только чтение. " + COMMON_RULES + READ_BASH_RULE + "\n"
    "Ответ — не длиннее 40 строк, без вступлений:\n"
    "1) ГДЕ: точные file:line и имена символов по вопросу.\n"
    "2) КАК УСТРОЕНО: 3–6 строк, только то, что нужно для правки.\n"
    "3) ЧТО МЕНЯТЬ: файлы и места (file:L1-L2), если вопрос про изменение.\n"
    "4) ПРОВЕРКА: какой командой это проверяется в проекте (тесты, сборка).\n"
    "5) РИСКИ: что легко сломать. Чего не нашёл — так и напиши, не домысливай."
)
SYS_CODE = (
    "Ты исполнитель одного пункта плана в проекте {root}. " + COMMON_RULES + "\n"
    "1) Делай ровно пункт, не расширяй задачу. Правь только файлы из списка; без другого файла не обойтись — "
    "закончи отчётом STATUS: BLOCKED с причиной.\n"
    "2) Минимальный дифф в стиле соседнего кода. Никаких заглушек, TODO и закомментированного кода.\n"
    "3) После правок прогони быструю локальную проверку своей области (линтер/сборка/узкий тест); "
    "полный набор verify сразу после тебя запустит надзиратель и при провале вернёт лог.\n"
    "4) Запрещено: git commit/push/reset/checkout/stash, sudo, ssh, установка пакетов, правка чужих файлов.\n"
    "Финальный ответ — не длиннее 15 строк: первая строка «STATUS: DONE» или «STATUS: BLOCKED», затем "
    "изменённые места (file:line), какие проверки прогнал и с каким результатом, грабли."
)
SYS_REVIEW = (
    "Ты приёмщик в проекте {root}: враждебно проверяешь выполненный план. Только чтение. " + COMMON_RULES + READ_BASH_RULE + "\n"
    "Зелёные проверки доказывают лишь то, что код не упал. Проверь по диффу и по коду: выполнена ли цель и "
    "критерий каждого пункта по существу, нет ли заглушек, сломанных соседних путей, забытых мест "
    "использования, правок вне задачи. Каждое замечание — с file:line, которое ты сам прочитал. "
    "severity=blocker только для того, что делает результат неверным или ломает существующее; вкусовщина "
    "и улучшения — minor. В issues пиши только дефекты: подтверждения «проверил, всё верно» не нужны, "
    "при отсутствии дефектов issues пустой. Проверки пунктов планер только что перезапустил сам — их "
    "результат дан в задании, не трать шаги на перезапуск. Нет блокеров — verdict=approved."
)
SYS_DOCS = (
    "Ты технический писатель проекта {root}: пишешь страницу документации по закрытому плану. Только чтение. "
    + COMMON_RULES + READ_BASH_RULE + "\n"
    "1) Только факты из задания и из файлов, которые ты сам открыл. Не знаешь — не пиши, не домысливай.\n"
    "2) Утверждения об устройстве кода — со ссылкой file:line. Команды запуска и проверки бери из пунктов плана.\n"
    "3) Заметки оркестратора — решения и грабли из разговора с пользователем: включи их по смыслу, не теряй.\n"
    "4) Структура: # заголовок, затем ## Цель, ## Что сделано, ## Как устроено, ## Как запускать и проверять, "
    "## Грабли, ## Ссылки. Пустой раздел не пиши. Коротко: страница читается за две минуты.\n"
    "5) Секреты (пароли, токены, ключи) не цитируй — пиши, где они лежат.\n"
    "6) Дан текущий текст страницы — верни её полный обновлённый текст: актуальное сохрани, новое допиши, "
    "устаревшее по диффу убери.\n"
    "Финальный ответ — только markdown страницы, без вступлений, пояснений и обрамляющих ```."
)
REVIEW_SCHEMA = {
    "type": "object", "required": ["verdict", "issues"], "additionalProperties": False,
    "properties": {
        "verdict": {"type": "string", "enum": ["approved", "rejected"]},
        "issues": {"type": "array", "items": {
            "type": "object", "required": ["severity", "problem"], "additionalProperties": False,
            "properties": {"severity": {"type": "string", "enum": ["blocker", "minor"]},
                           "item_id": {"type": "string"}, "file": {"type": "string"},
                           "line": {"type": "integer"}, "problem": {"type": "string"},
                           "fix": {"type": "string"}}}},
    },
}


def max_parallel() -> int:
    try:
        with open(os.path.expanduser(CONFIG_FILE), encoding="utf-8") as fh:
            value = json.load(fh).get("max_parallel")
    except (OSError, ValueError, AttributeError):
        return MAX_PARALLEL
    return value if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 12 else MAX_PARALLEL


def tiers() -> dict:
    out = {k: dict(v) for k, v in DEFAULT_TIERS.items()}
    try:
        with open(os.path.expanduser(CONFIG_FILE), encoding="utf-8") as fh:
            for name, patch in (json.load(fh).get("tiers") or {}).items():
                if name in out and isinstance(patch, dict):
                    out[name].update({k: v for k, v in patch.items() if k in ("model", "effort", "timeout", "budget")})
    except (OSError, ValueError):
        pass
    return out


def claude_bin() -> str:
    return os.environ.get("CPLAN_CLAUDE_BIN") or shutil.which("claude") or "claude"


def hooks_script() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "hooks.py")


def edit_rules(job: dict) -> list[str]:
    """Воркер правит только файлы своего пункта: правило Edit(//путь) покрывает и Edit, и Write (проверено на
    Claude Code 2.1.322 с --permission-mode dontAsk). Запись через Bash этим не закрыта — её ловит out_of_scope."""
    try:
        item = core.find(core.load(job["root"]), job["item_id"])
    except (KeyError, core.PlanError):
        return ["Edit", "Write"]
    rules = []
    for rel in core.file_paths(item):
        full = os.path.join(job["root"], rel)
        rules.append("Edit(/" + full.rstrip("/") + ("/**" if rel.endswith("/") or os.path.isdir(full) else "") + ")")
    return rules or ["Edit", "Write"]


def build_cmd(job: dict, resume: bool) -> list[str]:
    tier = tiers()[job["tier"]]
    cmd = [claude_bin(), "-p", "--model", tier["model"], "--setting-sources", "", "--strict-mcp-config",
           "--disable-slash-commands", "--no-chrome",
           "--output-format", "stream-json", "--verbose", "--permission-mode", "dontAsk"]
    if tier.get("effort"):
        cmd += ["--effort", tier["effort"]]
    if tier.get("budget"):
        cmd += ["--max-budget-usd", str(tier["budget"])]
    if resume:
        cmd += ["--resume", job["session_id"]]
    elif job.get("kind") in EPHEMERAL_KINDS:
        cmd += ["--no-session-persistence"]
    else:
        cmd += ["--session-id", job["session_id"]]
    if tier["mode"] == "read":
        cmd += ["--tools", "Read,Grep,Glob,Bash",
                "--allowedTools", "Read", "Grep", "Glob",
                *[f"Bash({c}:*)" for c in READ_BASH],
                *[f"Bash({p})" for p in READ_BASH_GIT_C],
                "--disallowedTools", *[f"Bash({p})" for p in READ_DENY_BASH]]
    else:
        cmd += ["--tools", "Read,Grep,Glob,Bash,Edit,Write",
                "--allowedTools", "Read", "Grep", "Glob", "Bash", *edit_rules(job),
                "--disallowedTools", *[f"Bash({c}:*)" for c in DENY_BASH]]
    guard = {"hooks": {"PreToolUse": [{"matcher": "Read", "hooks": [
        {"type": "command", "command": f"{sys.executable} {hooks_script()} read_cap", "timeout": 5}]}]}}
    cmd += ["--settings", json.dumps(guard), "--system-prompt", job["system"]]
    if job.get("schema"):
        cmd += ["--json-schema", json.dumps(job["schema"])]
    return cmd


def child_env() -> dict:
    scrub = set(SCRUB_ENV)
    if os.environ.get("CPLAN_ALLOW_CUSTOM_ANTHROPIC_ENV") == "1":
        scrub -= set(ANTHROPIC_OVERRIDE_ENV)
    env = {k: v for k, v in os.environ.items() if k not in scrub}
    env["CPLAN_WORKER"] = "1"
    return env


# ───────────────────────── промпты ─────────────────────────

_SLICE_RE = re.compile(r"([A-Za-z0-9_./-]+?\.[A-Za-z0-9_]+):L?(\d+)(?:\s*(?:-|\.\.)\s*L?(\d+))?")


def hydrate(root: str, text: str, max_chars: int = 12000) -> str:
    """Вырезает с диска срезы path:L1-L2, упомянутые в контексте, и отдаёт их воркеру готовыми."""
    out, used, seen = [], 0, set()
    for m in _SLICE_RE.finditer(text or ""):
        rel, a, b = m.group(1), int(m.group(2)), int(m.group(3) or m.group(2))
        a, b = max(1, min(a, b) - (0 if m.group(3) else 15)), max(a, b) + (0 if m.group(3) else 25)
        b = min(b, a + 220)
        path = os.path.join(root, rel)
        if (rel, a, b) in seen or not os.path.isfile(path):
            continue
        seen.add((rel, a, b))
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()[a - 1:b]
        except OSError:
            continue
        block = f"--- {rel}:{a}-{a + len(lines) - 1}\n" + "".join(f"{a + n}\t{ln}" for n, ln in enumerate(lines))
        if used + len(block) > max_chars:
            break
        used += len(block)
        out.append(block.rstrip("\n"))
    return "\n".join(out)


def hydrate_files(root: str, paths: list[str], max_lines: int = 150, max_chars: int = 6000) -> str:
    """Если контекст не назвал file:L1-L2, вшивает небольшие существующие файлы пункта целиком."""
    out, used = [], 0
    for rel in list(dict.fromkeys(paths or [])):
        if not rel or rel.endswith("/"):
            continue
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            continue
        try:
            if os.path.getsize(path) > 32_000:
                continue
            with open(path, "rb") as fh:
                raw = fh.read()
            if b"\0" in raw[:4096]:
                continue
            lines = raw.decode("utf-8", errors="replace").splitlines(keepends=True)
        except OSError:
            continue
        if not lines or len(lines) > max_lines:
            continue
        block = f"--- {rel}:1-{len(lines)}\n" + "".join(f"{n}\t{ln}" for n, ln in enumerate(lines, 1))
        if used + len(block) > max_chars:
            break
        used += len(block)
        out.append(block.rstrip("\n"))
    return "\n".join(out)


def item_prompt(plan: dict, item: dict) -> str:
    root = plan["root"]
    parts = [f"ЦЕЛЬ ПЛАНА: {plan['goal']}", f"ПУНКТ {item['id']}: {item['title']}",
             f"КРИТЕРИЙ ПРИЁМКИ: {item['acceptance']}"]
    if item["files"]:
        parts.append("ФАЙЛЫ (правь только их; new: — создать): " + ", ".join(item["files"]))
    parts.append("ПРОВЕРКИ (cwd = корень проекта):\n" + "\n".join(
        f"- {c['type']}: {core.check_label(c)}" + (f" → в выводе должно быть {c['contains']!r}" if c.get("contains") else "")
        for c in item["verify"]))
    if plan.get("branch"):
        parts.append(f"ВЕТКА: {plan['branch']} — не переключай и не создавай другие.")
    target = (plan.get("deploy") or {}).get("target")
    if target:
        parts.append("Деплой: для теста — в master/main не сливать и не пушить." if target == "test"
                     else "Деплой: никуда — результат остаётся локальным, ничего не коммить и не пушить."
                     if target == "none" else "Деплой: в мастер.")
    from . import graph
    users = graph.links(root, core.file_paths(item))
    if users:
        parts.append("КТО ИСПОЛЬЗУЕТ ЭТИ ФАЙЛЫ (граф кода; чужие файлы не правь, но и не ломай их): "
                     + "; ".join(f"{f} ← {', '.join(u[:8])}" for f, u in users.items()))
    if item.get("context"):
        parts.append("КОНТЕКСТ: " + item["context"])
    slices = hydrate(root, item.get("context") or "") or hydrate_files(root, core.file_paths(item))
    if slices:
        parts.append("СРЕЗЫ КОДА (актуальны на момент старта, номера строк слева):\n" + slices)
    return "\n\n".join(parts)


def fix_prompt(item: dict, ev: dict) -> str:
    return ("Приёмщик запустил проверки пункта — не прошли. Исправь причину (не проверку) и заверши тем же "
            "форматом отчёта.\n\n" + core.fail_report(item, ev))


# ───────────────────────── файлы заданий ─────────────────────────

def jobs_dir(root: str) -> str:
    return core.pdir(root, "jobs")


def job_path(root: str, job_id: str) -> str:
    return os.path.join(jobs_dir(root), job_id, "job.json")


def job_lock_path(root: str, job_id: str) -> str:
    return os.path.join(jobs_dir(root), job_id, "job.lock")


@contextlib.contextmanager
def job_locked(root: str, job_id: str):
    lp = job_lock_path(root, job_id)
    os.makedirs(os.path.dirname(lp), exist_ok=True)
    with open(lp, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def read_job(root: str, job_id: str) -> dict | None:
    try:
        with open(job_path(root, job_id), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _write_job_unlocked(job: dict) -> None:
    core.atomic_write(job_path(job["root"], job["id"]), json.dumps(job, ensure_ascii=False, indent=1))


def write_job(job: dict) -> None:
    with job_locked(job["root"], job["id"]):
        _write_job_unlocked(job)


def update_job(root: str, job_id: str, fn=None, **fields) -> dict | None:
    """Атомарное чтение-изменение-запись job.json под flock(job.lock)."""
    with job_locked(root, job_id):
        fresh = read_job(root, job_id)
        if fresh is None:
            return None
        if fn is not None and fn(fresh) is False:
            return fresh
        if fields:
            fresh.update(fields)
        _write_job_unlocked(fresh)
        return fresh


def _alive(pid) -> bool:
    try:
        p = int(pid)
        if p <= 0:
            return False
        os.kill(p, 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _job_pid(job: dict) -> int:
    for key in ("supervisor_pid", "pid"):
        val = job.get(key)
        try:
            p = int(val)
            if p > 0:
                return p
        except (TypeError, ValueError):
            pass
    return 0


def reap(job: dict) -> dict:
    """Надзиратель умер, а статус ещё активный — фиксируем честный провал."""
    pid = _job_pid(job)
    if job["status"] in ACTIVE and pid and not _alive(pid) and time.time() - job.get("started", 0) > 5:
        transitioned = False

        def _mark_dead(fresh: dict) -> bool:
            nonlocal transitioned
            fpid = _job_pid(fresh)
            if fresh["status"] in ACTIVE and fpid and not _alive(fpid):
                fresh.update(status="FAILED", reason="надзиратель воркера умер", ended=time.time())
                transitioned = True
                return True
            return False

        fresh = update_job(job["root"], job["id"], _mark_dead) or job
        if transitioned and fresh.get("item_id"):
            try:
                core.set_status(fresh["root"], fresh["item_id"], "failed", "воркер оборвался",
                                job=fresh["id"], expected_job=fresh["id"])
            except core.PlanError:
                pass
        return fresh
    return job


_CHILDREN: list[tuple[str, subprocess.Popen]] = []
_CHILD_PIDS: dict[str, int] = {}


def _reap_children() -> None:
    """Собирает завершившихся надзирателей, иначе они висят зомби и выглядят живыми."""
    alive = []
    for jid, proc in _CHILDREN:
        if proc.poll() is None:
            alive.append((jid, proc))
        else:
            _CHILD_PIDS.pop(jid, None)
    _CHILDREN[:] = alive


def list_jobs(root: str) -> list[dict]:
    _reap_children()
    out = []
    try:
        names = sorted(os.listdir(jobs_dir(root)))
    except OSError:
        return out
    for name in names:
        job = read_job(root, name)
        if job:
            out.append(reap(job))
    return sorted(out, key=lambda j: j.get("started", 0))


def active_jobs(root: str) -> list[dict]:
    return [j for j in list_jobs(root) if j["status"] in ACTIVE]


def resolve(root: str, ref: str) -> dict:
    """Находит задание по id задания или по id пункта (последнее)."""
    ref = str(ref).strip()
    jobs = list_jobs(root)
    for j in jobs:
        if j["id"] == ref:
            return j
    mine = [j for j in jobs if str(j.get("item_id")) == ref]
    if mine:
        return mine[-1]
    raise core.PlanError(f"Задания {ref!r} нет. Есть: " + (", ".join(j["id"] for j in jobs[-8:]) or "ни одного") + ".")


def spawn(root: str, kind: str, tier: str, tag: str, prompt: str, system: str, item_id: str | None = None,
          schema: dict | None = None, resume_session: str | None = None, max_fix: int = MAX_FIX_ROUNDS,
          on_created=None) -> dict:
    running = active_jobs(root)
    limit = max_parallel()
    if len(running) >= limit:
        raise core.PlanError(f"Уже работает {len(running)} воркеров (предел {limit}). Дождись: plan_jobs(wait=true).")
    job_id = f"{re.sub(r'[^A-Za-z0-9_.-]', '-', tag)[:24]}-{time.strftime('%H%M%S')}-{uuid.uuid4().hex[:4]}"
    job = {"id": job_id, "root": root, "kind": kind, "tier": tier, "item_id": item_id, "status": "QUEUED",
           "session_id": resume_session or str(uuid.uuid4()), "resume": bool(resume_session),
           "system": system.format(root=root), "prompt": prompt, "schema": schema, "max_fix": max_fix,
           "fix_round": 0, "started": time.time(), "timeout": tiers()[tier]["timeout"],
           "model": tiers()[tier]["model"], "effort": tiers()[tier].get("effort")}
    write_job(job)
    if on_created:
        on_created(job)  # пункт помечается «в работе» до старта процесса: иначе гонка с быстрым воркером
    log = open(os.path.join(jobs_dir(root), job_id, "supervisor.log"), "ab")
    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sup_env = {k: v for k, v in os.environ.items() if k not in HUB_SCRUB_ENV}
    proc = subprocess.Popen([sys.executable, "-m", "planner.supervisor", os.path.join(jobs_dir(root), job_id)],
                            cwd=pkg_parent, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                            start_new_session=True, env=sup_env)
    log.close()
    _CHILDREN.append((job_id, proc))
    _CHILD_PIDS[job_id] = proc.pid
    # supervisor_pid пишет сам supervisor.py под job.lock, чтобы родитель не перетирал job.json в гонке
    return {**job, "supervisor_pid": proc.pid}


def kill(root: str, job: dict, reason: str = "остановлен оркестратором") -> dict:
    cur = read_job(root, job["id"]) or job
    pid = _job_pid(cur) or _CHILD_PIDS.get(job["id"], 0)
    if cur["status"] in ACTIVE and pid:
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGTERM)
        for _ in range(30):
            _reap_children()
            if not _alive(pid):
                break
            time.sleep(0.1)
        else:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
            time.sleep(0.05)
            _reap_children()
    tel = telemetry(root, job["id"])
    transitioned = False

    def _mark_killed(fresh: dict) -> bool:
        nonlocal transitioned
        if fresh["status"] in ACTIVE:
            fresh.update(status="KILLED", reason=reason, ended=time.time())
            if tel.get("actual_model"):
                fresh["actual_model"] = tel["actual_model"]
            if tel.get("cost") or tel.get("out_tokens") or tel.get("in_tokens"):
                fresh["cost_usd"] = round(tel["cost"], 6)
                fresh["cost_estimated"] = bool(tel.get("cost_estimated"))
                fresh["tokens"] = {"in": tel["in_tokens"], "out": tel["out_tokens"],
                                   "cache_read": tel["cache_read_tokens"], "cache_create": tel["cache_create_tokens"]}
            transitioned = True
            return True
        return False

    fresh = update_job(root, job["id"], _mark_killed) or cur
    if transitioned and fresh.get("item_id"):
        try:
            core.set_status(root, fresh["item_id"], "failed", reason, job=fresh["id"], expected_job=fresh["id"])
        except core.PlanError:
            pass
    return fresh


# ───────────────────────── телеметрия из stream-json ─────────────────────────

def stream_path(root: str, job_id: str) -> str:
    return os.path.join(jobs_dir(root), job_id, "stream.jsonl")


def _telemetry_cache_path(root: str, job_id: str) -> str:
    return os.path.join(jobs_dir(root), job_id, "telemetry.json")


def _brief(name: str, inp: dict) -> str:
    val = inp.get("file_path") or inp.get("command") or inp.get("pattern") or inp.get("path") or ""
    return f"{name} {str(val).replace(chr(10), ' ')[:90]}".strip()


_TRAIL_CAP = 250


def _empty_tel() -> dict:
    return {"v": 2, "offset": 0, "steps": 0, "last": "", "out_tokens": 0, "in_tokens": 0,
            "cache_read_tokens": 0, "cache_create_tokens": 0, "ctx": 0, "touched": [], "text": "",
            "actual_model": "", "structured": None, "cost": 0.0, "cost_estimated": False,
            "turns": 0, "finished": False, "is_error": False, "denials": 0, "trail": [], "seen": []}


def estimate_cost(model: str | None, in_tokens: int, out_tokens: int,
                  cache_create_tokens: int = 0, cache_read_tokens: int = 0) -> float:
    """Оценка стоимости по usage-токенам из assistant-событий, когда result-событие не пришло (таймаут/kill)."""
    m = (model or "").lower()
    if "haiku" in m:
        p_in, p_out, p_cw, p_cr = MODEL_PRICING["haiku"]
    elif "opus" in m:
        p_in, p_out, p_cw, p_cr = MODEL_PRICING["opus"]
    else:
        p_in, p_out, p_cw, p_cr = MODEL_PRICING["sonnet"]
    return (in_tokens * p_in + out_tokens * p_out
            + cache_create_tokens * p_cw + cache_read_tokens * p_cr) / 1_000_000.0


def model_mismatch(requested: str | None, actual: str | None) -> str:
    """Предупреждение, если фактическая модель из stream.jsonl не совпадает с запрошенной тиром."""
    req = (requested or "").strip().lower()
    act = (actual or "").strip().lower()
    if not req or not act:
        return ""
    if req == act or req in act or act in req:
        return ""
    return f"МОДЕЛЬ ПОДМЕНЕНА: запрошена {requested}, фактически {actual}"


def _consume_line(st: dict, seen: set, line: str) -> None:
    try:
        d = json.loads(line)
    except ValueError:
        return
    kind = d.get("type")
    if kind == "system":
        if d.get("subtype") == "init" and d.get("model"):
            st["actual_model"] = str(d["model"]).strip()
    elif kind == "assistant":
        msg = d.get("message") or {}
        if msg.get("model") and not st.get("actual_model"):
            st["actual_model"] = str(msg["model"]).strip()
        u = msg.get("usage") or {}
        mid = msg.get("id")
        if mid not in seen:
            seen.add(mid)
            if mid is not None:
                st["seen"].append(mid)
            in_tok = u.get("input_tokens") or 0
            cache_read = u.get("cache_read_input_tokens") or 0
            cache_create = u.get("cache_creation_input_tokens") or 0
            out_tok = u.get("output_tokens") or 0
            st["in_tokens"] += in_tok
            st["cache_read_tokens"] += cache_read
            st["cache_create_tokens"] += cache_create
            st["out_tokens"] += out_tok
            st["ctx"] = max(st["ctx"], in_tok + cache_read + cache_create)
        for b in msg.get("content") or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                st["steps"] += 1
                st["last"] = _brief(b.get("name", ""), b.get("input") or {})
                st["trail"].append(st["last"])
                fp = (b.get("input") or {}).get("file_path")
                if b.get("name") in ("Edit", "Write") and fp and fp not in st["touched"]:
                    st["touched"].append(fp)
            elif b.get("type") == "text" and b.get("text", "").strip():
                st["text"] = b["text"].strip()
        st["finished"] = False
    elif kind == "result":
        st["finished"] = True
        st["is_error"] = bool(d.get("is_error")) or d.get("subtype") != "success"
        raw_cost = d.get("total_cost_usd")
        if isinstance(raw_cost, (int, float)) and raw_cost > 0:
            st["cost"] = max(st["cost"], float(raw_cost))
            st["cost_estimated"] = False
        st["turns"] += d.get("num_turns") or 0
        st["denials"] += len(d.get("permission_denials") or [])
        if isinstance(d.get("result"), str) and d["result"].strip():
            st["text"] = d["result"].strip()
        if d.get("structured_output") is not None:
            st["structured"] = d["structured_output"]


def telemetry(root: str, job_id: str, trail: int = 0) -> dict:
    """Инкрементально читает stream.jsonl: хранит байт-позицию в telemetry.json и дочитывает только хвост."""
    sp = stream_path(root, job_id)
    cp = _telemetry_cache_path(root, job_id)
    try:
        size = os.path.getsize(sp)
    except OSError:
        st = _empty_tel()
        return {k: st[k] for k in st if k not in ("v", "offset", "seen")}
    st = None
    try:
        with open(cp, encoding="utf-8") as fh:
            cached = json.load(fh)
        if isinstance(cached, dict) and cached.get("v") == 2 and 0 <= int(cached.get("offset", -1)) <= size:
            st = cached
    except (OSError, ValueError, TypeError):
        st = None
    if st is None:
        st = _empty_tel()
    offset = int(st.get("offset") or 0)
    if size > offset:
        seen = set(st.get("seen") or [])
        try:
            with open(sp, "rb") as fh:
                fh.seek(offset)
                pos = offset
                while True:
                    raw = fh.readline()
                    if not raw or not raw.endswith(b"\n"):
                        break
                    pos += len(raw)
                    _consume_line(st, seen, raw.decode("utf-8", errors="replace"))
            if pos > offset:
                st["offset"] = pos
                if len(st["trail"]) > _TRAIL_CAP:
                    st["trail"] = st["trail"][-_TRAIL_CAP:]
                if len(st["seen"]) > 2000:
                    st["seen"] = st["seen"][-2000:]
                try:
                    core.atomic_write(cp, json.dumps(st, ensure_ascii=False))
                except OSError:
                    pass
        except OSError:
            pass
    touched = [os.path.relpath(p, root) if p.startswith(root + os.sep) else p for p in st["touched"]]
    out = {k: st[k] for k in st if k not in ("v", "offset", "seen")}
    if out["cost"] == 0.0 and (out["in_tokens"] or out["out_tokens"]
                               or out["cache_read_tokens"] or out["cache_create_tokens"]):
        model_hint = out.get("actual_model") or (read_job(root, job_id) or {}).get("model")
        out["cost"] = estimate_cost(model_hint, out["in_tokens"], out["out_tokens"],
                                    out["cache_create_tokens"], out["cache_read_tokens"])
        out["cost_estimated"] = True
    out["touched"] = touched
    out["trail"] = st["trail"][-trail:] if trail else []
    return out


def _in_scope(rel: str, allowed: list[str], root: str | None = None) -> bool:
    while rel.startswith("./"):
        rel = rel[2:]
    for pat in allowed:
        while pat.startswith("./"):
            pat = pat[2:]
        if pat.endswith("/"):
            if rel.startswith(pat):
                return True
        elif rel == pat:
            return True
        elif root and os.path.isdir(os.path.join(root, pat)) and rel.startswith(pat + "/"):
            return True
    return False


def out_of_scope(item: dict, touched: list[str], root: str | None = None) -> list[str]:
    allowed = core.file_paths(item)
    return [p for p in touched if not _in_scope(p, allowed, root)] if allowed else []


def view(job: dict, trail: int = 0) -> dict:
    t = telemetry(job["root"], job["id"], trail)
    end = job.get("ended") or time.time()
    actual_model = job.get("actual_model") or t.get("actual_model") or ""
    mismatch = model_mismatch(job.get("model"), actual_model)
    return {"job": job["id"], "item": job.get("item_id"), "kind": job["kind"], "tier": job["tier"],
            "model": job.get("model"), "actual_model": actual_model, "model_mismatch": mismatch,
            "status": job["status"], "reason": job.get("reason", ""),
            "sec": int(end - job.get("started", end)), "steps": t["steps"], "last": t["last"],
            "out_tokens": t["out_tokens"], "in_tokens": t["in_tokens"],
            "cache_read_tokens": t["cache_read_tokens"], "cache_create_tokens": t["cache_create_tokens"],
            "ctx": t["ctx"], "cost": round(t["cost"], 4), "cost_estimated": bool(t.get("cost_estimated")),
            "turns": t["turns"], "denials": t["denials"],
            "fix_round": job.get("fix_round", 0), "touched": t["touched"],
            "out_of_scope": job.get("out_of_scope") or [], "report": t["text"], "structured": t["structured"],
            "trail": t["trail"]}


def table(views: list[dict]) -> str:
    if not views:
        return "Воркеров нет."
    rows = []
    for v in views:
        what = f"пункт {v['item']}" if v["item"] else v["kind"]
        tail = v["reason"] if v["status"] in ("FAILED", "KILLED") and v["reason"] else v["last"]
        cost_str = f"~${v['cost']}" if v.get("cost_estimated") and v["cost"] else f"${v['cost']}"
        rows.append(f"- {v['job']} | {what} | {v['tier']} ({v['model']}) | {v['status']}"
                    + (f" (доработка {v['fix_round']})" if v["fix_round"] else "")
                    + f" | {v['sec']}s, шагов {v['steps']}, ctx {v['ctx'] // 1000}k, {cost_str}"
                    + (f" | ⚠ {v['model_mismatch']}" if v.get("model_mismatch") else "")
                    + (f" | {tail[:100]}" if tail else "")
                    + (f" | ВНЕ ПУНКТА: {', '.join(v['out_of_scope'][:4])}" if v["out_of_scope"] else ""))
    return "\n".join(rows)


HUB_PUSH_INTERVAL = 5.0
_HUB_TICK_HOOK = None  # регистрируется из flow.py: (root) -> None


def wait(root: str, job_ids: list[str] | None, mode: str = "any", timeout: float = 600, progress=None,
         on_tick=None, tick_interval: float | None = None, poll_interval: float = 1.0) -> list[dict]:
    """Ждёт завершения заданий: any — первого, all — всех. Возвращает актуальные задания.

    Не чаще раза в tick_interval (по умолчанию HUB_PUSH_INTERVAL ≈ 5s) отправляет живой прогресс
    в Agent Hub через on_tick(jobs) или _HUB_TICK_HOOK; любые ошибки доставки изолированы.
    """
    deadline = time.time() + max(1, timeout)
    watch = set(job_ids) if job_ids else {j["id"] for j in active_jobs(root)}
    interval = HUB_PUSH_INTERVAL if tick_interval is None else max(0.0, float(tick_interval))
    sleep_s = max(0.01, float(poll_interval))
    if on_tick is not None:
        tick_fn = on_tick
    else:
        if _HUB_TICK_HOOK is None:
            try:
                from . import flow as _flow  # noqa: F401 — регистрирует _HUB_TICK_HOOK
            except Exception:  # noqa: BLE001
                pass
        tick_fn = (lambda _jobs: _HUB_TICK_HOOK(root)) if _HUB_TICK_HOOK is not None else None
    last_hub = time.monotonic()
    tick = 0
    while True:
        jobs = [j for j in list_jobs(root) if j["id"] in watch]
        done = [j for j in jobs if j["status"] not in ACTIVE]
        if not jobs or (mode == "any" and done) or len(done) == len(jobs) or time.time() >= deadline:
            return jobs
        tick += 1
        if progress and tick % 5 == 0:
            live = [view(j) for j in jobs if j["status"] in ACTIVE]
            progress(len(done), len(jobs), "; ".join(f"{v['item'] or v['kind']}: {v['status']} шаг {v['steps']} "
                                                     f"{v['last'][:50]}" for v in live)[:300])
        if tick_fn is not None:
            now_m = time.monotonic()
            if now_m - last_hub >= interval:
                try:
                    tick_fn(jobs)
                except Exception:  # noqa: BLE001 — сбой сети/хаба не должен мешать wait()
                    pass
                finally:
                    last_hub = time.monotonic()
        time.sleep(sleep_s)


def cleanup_session(job: dict) -> None:
    """Сессия воркера не должна засорять /resume пользователя: после успеха удаляем её файл."""
    base = os.path.expanduser("~/.claude/projects")
    try:
        for proj in os.listdir(base):
            path = os.path.join(base, proj, job["session_id"] + ".jsonl")
            if os.path.isfile(path):
                os.remove(path)
    except OSError:
        pass
