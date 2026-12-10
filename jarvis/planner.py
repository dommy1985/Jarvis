"""Planner: una chiamata al giorno a `claude -p` che produce il briefing.

Il planner riceve solo task aperti ed eligible, senza strumenti né file: deve restituire
un JSON conforme a `schema()`. Le regole di progetto vengono applicate dopo, qui.
"""

import json
import sqlite3
from datetime import datetime, timezone
from typing import Callable

from jarvis import i18n, outcomes, providers, runs
from jarvis.briefing import MORE_BATCH, count_reserves
from jarvis.config import Config
from jarvis.i18n import t

MAX_DESCRIPTION = 1500
MAX_RESERVES = 5  # riserve tenute per sostituire le voci saltate
TRACK_RECORD_DAYS = 30

# (system prompt, messaggio, schema JSON, modello, timeout) -> output strutturato
ClaudeRunner = Callable[[str, str, dict, str, int], dict]


class PlannerError(RuntimeError):
    pass


class BriefingLocked(PlannerError):
    """Il briefing del giorno è già stato inviato: rigenerarlo richiede force."""


def schema(cfg: Config) -> dict:
    item = {
        "type": "object",
        "additionalProperties": False,
        "required": ["task_id", "type", "executor", "estimate_hours", "rationale"],
        "properties": {
            "task_id": {"type": "integer"},
            "type": {"type": "string", "enum": sorted(cfg.raw["routing"])},
            "executor": {"type": "string", "enum": sorted(cfg.raw["executors"])},
            "estimate_hours": {"type": "number", "minimum": 0},
            "rationale": {"type": "string"},
            # opzionale: task_id delle voci di oggi di cui questo task ha bisogno del codice (run impilati)
            "depends_on": {"type": "array", "items": {"type": "integer"}},
        },
    }
    return {
        "type": "object",
        "additionalProperties": False,
        # `reserves` non è obbligatorio: un modello che non le dà non deve far fallire il briefing.
        "required": ["summary", "items"],
        "properties": {
            "summary": {"type": "string"},
            "items": {"type": "array", "items": item},
            "reserves": {"type": "array", "items": item},
        },
    }


def runner_for(cfg: Config, section: str = "planner", executor_name: str | None = None) -> ClaudeRunner:
    """Runner strutturato del provider dell'esecutore configurato in `planner` o `commands` (o `executor_name`)."""
    name = executor_name or cfg.raw[section]["executor"]
    provider = providers.get(cfg.raw["executors"][name]["cli"])

    def run(system: str, message: str, json_schema: dict, model: str, timeout: int) -> dict:
        try:
            return providers.call_structured(provider, system, message, json_schema, model, timeout)
        except providers.ProviderError as e:
            raise PlannerError(str(e)) from e

    return run


def _redacted(cfg: Config, task: sqlite3.Row) -> bool:
    return task["source"] == "jira" or bool(cfg.projects.get(task["project"], {}).get("redact_description"))


def candidates(
    conn: sqlite3.Connection,
    cfg: Config,
    today: str,
    focus: list[str] | None = None,
    exclude_ids: set[int] | None = None,
) -> list[dict]:
    excluded = {s.lower() for s in cfg.planner["exclude_statuses"]}
    only = cfg.focus_projects(focus)  # briefing concentrato: solo i task di questi progetti
    paused = {name for name, p in cfg.projects.items() if p.get("paused")}
    rows = conn.execute(
        """SELECT * FROM tasks WHERE is_open = 1 AND eligible = 1 AND planner_excluded = 0
               AND (snoozed_until IS NULL OR snoozed_until <= ?)
           ORDER BY updated_at DESC""",
        (today,),
    ).fetchall()
    tasks = []
    for r in rows:
        if exclude_ids and r["id"] in exclude_ids:
            continue
        if r["source_status"].lower() in excluded or r["project"] in paused:
            continue
        if only is not None and r["project"] not in only:
            continue
        task = {
            "task_id": r["id"],
            "ref": r["external_id"],
            "project": r["project"],
            "type": r["type"],
            "status": r["source_status"],
            "title": r["title"],
            "labels": json.loads(r["labels"]),
            "age_days": (datetime.fromisoformat(today) - datetime.fromisoformat(r["first_seen_at"][:10])).days,
        }
        if not _redacted(cfg, r) and r["description"]:
            task["description"] = r["description"][:MAX_DESCRIPTION]
        tasks.append(task)
        if len(tasks) == cfg.planner["max_tasks"]:
            break
    return tasks


def _step_down(cfg: Config, executor_name: str, cheaper: str | None) -> str:
    """Abbassa a `cheaper` solo esecutori non umani la cui CLI ha capability `cost`."""
    if not cheaper or executor_name == cheaper:
        return executor_name
    ex = cfg.raw["executors"].get(executor_name, {})
    if ex.get("human") or not providers.can(ex.get("cli"), "cost"):
        return executor_name
    return cheaper


def _message(
    cfg: Config,
    hours: float,
    tasks: list[dict],
    focus: list[str] | None = None,
    track_record: list[dict] | None = None,
    *,
    capped: bool = False,
) -> str:
    executors = {
        name: (t("planner.by_hand", owner=cfg.owner_name) if e.get("human") else f"{e['cli']} · {e['model']}")
        for name, e in cfg.raw["executors"].items()
    }
    cheaper = cfg.budget["cheaper_executor"] if capped else None
    routing = {k: _step_down(cfg, v, cheaper) for k, v in cfg.raw["routing"].items()}
    context = {"available_hours": hours, "executors": executors, "routing": routing}
    if capped and cheaper:
        context["daily_budget_exceeded"] = True
    if focus:
        context["focus_projects"] = sorted(cfg.focus_projects(focus))
    if track_record:
        context["track_record"] = track_record
    return (
        json.dumps(context, ensure_ascii=False, indent=1)
        + "\n\n<tasks>\n" + json.dumps(tasks, ensure_ascii=False, indent=1) + "\n</tasks>"
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _budget_choice(conn: sqlite3.Connection, cfg: Config, date: str) -> tuple[bool, str | None, str]:
    budget_cfg = cfg.budget
    cap, cheaper = budget_cfg["daily_cap_usd"], budget_cfg["cheaper_executor"]
    capped = bool(cap is not None and cheaper and runs.daily_spend(conn, date, cfg.tz) >= cap)
    planner_name = _step_down(cfg, cfg.planner["executor"], cheaper if capped else None)
    return capped, cheaper, planner_name


def _resolve_executor(cfg: Config, task: dict, item: dict, capped: bool, cheaper: str | None) -> tuple[str, str]:
    executor_name, source = cfg.executor_for(task["project"], item["type"], item["executor"])
    if capped and source != "project_rule":
        executor_name = _step_down(cfg, executor_name, cheaper)
    return executor_name, source


def _insert_reserves(
    conn: sqlite3.Connection,
    cfg: Config,
    briefing_id: int,
    candidates_list: list[dict],
    by_id: dict[int, dict],
    seen_item_ids: set[int],
    seen_reserve_ids: set[int],
    start_rank: int,
    capped: bool,
    cheaper: str | None,
) -> None:
    rank = start_rank
    added = 0
    for item in candidates_list:
        if added == MAX_RESERVES:
            break
        task = by_id.get(item["task_id"])
        if task is None or task["task_id"] in seen_item_ids or task["task_id"] in seen_reserve_ids:
            continue
        executor_name, source = _resolve_executor(cfg, task, item, capped, cheaper)
        rank += 1
        added += 1
        seen_reserve_ids.add(task["task_id"])
        conn.execute(
            """INSERT INTO briefing_reserves (briefing_id, task_id, rank, proposed_type, proposed_executor,
                   estimate_hours, rationale, decision_source)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (briefing_id, task["task_id"], rank, item["type"], executor_name,
             item["estimate_hours"], item["rationale"], source),
        )


def _fetch_items(conn: sqlite3.Connection, briefing_id: int, min_position: int = 1) -> list[dict]:
    rows = conn.execute(
        """SELECT i.position, i.proposed_type, i.proposed_executor, i.final_executor, i.estimate_hours,
                  i.rationale, i.decision_source, i.status, t.external_id, t.project, t.title, t.url,
                  (SELECT group_concat(d.position, ', ') FROM briefing_items d, json_each(i.depends_on) j
                   WHERE d.briefing_id = i.briefing_id AND d.task_id = j.value) AS after
           FROM briefing_items i JOIN tasks t ON t.id = i.task_id
           WHERE i.briefing_id = ? AND i.position >= ? ORDER BY i.position""",
        (briefing_id, min_position),
    ).fetchall()
    return [dict(i) for i in rows]


def plan(
    conn: sqlite3.Connection,
    cfg: Config,
    date: str,
    available_hours: float | None = None,
    force: bool = False,
    runner: ClaudeRunner | None = None,
    focus: list[str] | None = None,
) -> int:
    """Genera (o rigenera) il briefing del giorno e restituisce il suo id. Con `focus` (chiavi di progetto) il
    planner vede solo i task di quei progetti: vale solo per questo briefing, domani si riparte da tutti."""
    focus = list(focus) or None if focus else None
    hours = cfg.available_hours if available_hours is None else available_hours
    # I briefing dei giorni passati mai confermati non valgono più.
    conn.execute("UPDATE briefings SET status = 'expired' WHERE date < ? AND status IN ('draft', 'sent')", (date,))
    existing = conn.execute("SELECT id, status FROM briefings WHERE date = ?", (date,)).fetchone()
    if existing and existing["status"] in ("sent", "confirmed") and not force:
        raise BriefingLocked(t("planner.err.locked", date=date, status=existing["status"]))

    capped, cheaper, planner_name = _budget_choice(conn, cfg, date)
    runner = runner or runner_for(cfg, "planner", planner_name)
    tasks = candidates(conn, cfg, date, focus)
    executor = cfg.raw["executors"][planner_name]
    output, error = None, None
    if tasks:
        track_record = outcomes.executor_stats(conn, days=TRACK_RECORD_DAYS, as_of=date, tz=cfg.tz)
        try:
            output = runner(
                cfg.fill(i18n.prompt("planner")),
                _message(cfg, hours, tasks, focus, track_record, capped=capped),
                schema(cfg),
                executor["model"], cfg.planner["timeout_seconds"],
            )
        except PlannerError as e:
            error = str(e)
    else:
        where = t("planner.no_tasks_in", projects=", ".join(focus)) if focus else ""
        output = {"summary": t("planner.no_tasks", where=where), "items": []}

    by_id = {t["task_id"]: t for t in tasks}
    conn.execute("BEGIN")
    try:
        if existing:
            # I run già creati (piani, lavori) restano, solo scollegati dalle voci che sostituiamo.
            conn.execute("""UPDATE runs SET briefing_item_id = NULL WHERE briefing_item_id IN
                            (SELECT id FROM briefing_items WHERE briefing_id = ?)""", (existing["id"],))
            conn.execute("DELETE FROM briefing_items WHERE briefing_id = ?", (existing["id"],))
            conn.execute("DELETE FROM briefing_reserves WHERE briefing_id = ?", (existing["id"],))
            conn.execute(
                """UPDATE briefings SET available_hours = ?, status = ?, planner_executor = ?, raw_output = ?,
                       error = ?, telegram_message_id = NULL, created_at = ?, sent_at = NULL, confirmed_at = NULL,
                       focus = ?
                   WHERE id = ?""",
                (hours, "failed" if error else "draft", planner_name,
                 json.dumps(output, ensure_ascii=False) if output else None, error, _now(),
                 json.dumps(focus) if focus else None, existing["id"]),
            )
            briefing_id = existing["id"]
        else:
            briefing_id = conn.execute(
                """INSERT INTO briefings (date, available_hours, status, planner_executor, raw_output, error, created_at,
                                         focus)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (date, hours, "failed" if error else "draft", planner_name,
                 json.dumps(output, ensure_ascii=False) if output else None, error, _now(),
                 json.dumps(focus) if focus else None),
            ).lastrowid

        position = 0
        earlier: set[int] = set()  # dipendenze solo verso voci precedenti: niente cicli (A→B e B→A) che aspettano per sempre
        for item in (output or {}).get("items", []):
            task = by_id.get(item["task_id"])
            if task is None or task["task_id"] in earlier:
                continue  # id inventato, task non passato al planner o duplicato
            executor_name, source = _resolve_executor(cfg, task, item, capped, cheaper)
            position += 1
            # Solo dipendenze verso le voci di oggi già elencate: id inventati, il task stesso e i cicli si ignorano.
            depends = sorted({d for d in item.get("depends_on") or [] if isinstance(d, int) and d in earlier})
            earlier.add(task["task_id"])
            conn.execute(
                """INSERT INTO briefing_items (briefing_id, task_id, position, proposed_type, proposed_executor,
                       estimate_hours, rationale, decision_source, depends_on)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (briefing_id, task["task_id"], position, item["type"], executor_name,
                 item["estimate_hours"], item["rationale"], source, json.dumps(depends) if depends else None),
            )
        _insert_reserves(conn, cfg, briefing_id, (output or {}).get("reserves") or [], by_id,
                         earlier, set(), 0, capped, cheaper)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    if error:
        raise PlannerError(error)
    return briefing_id


def plan_more(
    conn: sqlite3.Connection,
    cfg: Config,
    date: str,
    runner: ClaudeRunner | None = None,
    batch: int = MORE_BATCH,
) -> dict:
    """Chiede al planner il lotto successivo di task escludendo quelli già nel briefing di oggi.

    Non tocca le voci esistenti né mette in snooze alcun task. Accoda fino a `batch` voci come `proposed`
    e riversa eventuali voci extra + riserve in `briefing_reserves`.
    """
    row = conn.execute("SELECT id, status, available_hours, focus FROM briefings WHERE date = ?", (date,)).fetchone()
    if row is None or row["status"] in ("failed", "expired"):
        raise PlannerError(t("server.no_valid_briefing"))
    briefing_id, hours = row["id"], row["available_hours"]
    focus = json.loads(row["focus"]) if row["focus"] else None
    exclude_ids = {r["task_id"] for r in conn.execute(
        "SELECT task_id FROM briefing_items WHERE briefing_id = ?", (briefing_id,)
    ).fetchall()}
    tasks = candidates(conn, cfg, date, focus, exclude_ids=exclude_ids)
    if not tasks:
        return {"added": [], "remaining_reserves": count_reserves(conn, briefing_id, date), "focus": focus}

    capped, cheaper, planner_name = _budget_choice(conn, cfg, date)
    runner = runner or runner_for(cfg, "planner", planner_name)
    executor = cfg.raw["executors"][planner_name]
    track_record = outcomes.executor_stats(conn, days=TRACK_RECORD_DAYS, as_of=date, tz=cfg.tz)
    output = runner(
        cfg.fill(i18n.prompt("planner")),
        _message(cfg, hours, tasks, focus, track_record, capped=capped),
        schema(cfg),
        executor["model"], cfg.planner["timeout_seconds"],
    )

    by_id = {task["task_id"]: task for task in tasks}
    conn.execute("BEGIN")
    try:
        current = conn.execute("SELECT id, status FROM briefings WHERE date = ?", (date,)).fetchone()
        if current is None or current["id"] != briefing_id or current["status"] in ("failed", "expired"):
            raise BriefingLocked(t("planner.err.locked", date=date, status=current["status"] if current else "missing"))
        existing_ids = {r["task_id"] for r in conn.execute(
            "SELECT task_id FROM briefing_items WHERE briefing_id = ?", (briefing_id,)
        ).fetchall()}
        start_pos = conn.execute(
            "SELECT COALESCE(MAX(position), 0) + 1 FROM briefing_items WHERE briefing_id = ?", (briefing_id,)
        ).fetchone()[0]
        position = start_pos - 1
        earlier: set[int] = set()
        inserted_count = 0
        overflow: list[dict] = []
        for item in (output or {}).get("items", []):
            task = by_id.get(item["task_id"])
            if task is None or task["task_id"] in existing_ids:
                continue
            if inserted_count >= batch:
                overflow.append(item)
                continue
            executor_name, source = _resolve_executor(cfg, task, item, capped, cheaper)
            position += 1
            depends = sorted({d for d in item.get("depends_on") or [] if isinstance(d, int) and d in earlier})
            earlier.add(task["task_id"])
            existing_ids.add(task["task_id"])
            inserted_count += 1
            conn.execute(
                """INSERT INTO briefing_items (briefing_id, task_id, position, proposed_type, proposed_executor,
                       estimate_hours, rationale, decision_source, depends_on)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (briefing_id, task["task_id"], position, item["type"], executor_name,
                 item["estimate_hours"], item["rationale"], source, json.dumps(depends) if depends else None),
            )
        conn.execute("DELETE FROM briefing_reserves WHERE briefing_id = ? AND used = 0", (briefing_id,))
        used_reserve_ids = {r["task_id"] for r in conn.execute(
            "SELECT task_id FROM briefing_reserves WHERE briefing_id = ?", (briefing_id,)
        ).fetchall()}
        start_rank = conn.execute(
            "SELECT COALESCE(MAX(rank), 0) FROM briefing_reserves WHERE briefing_id = ?", (briefing_id,)
        ).fetchone()[0]
        _insert_reserves(conn, cfg, briefing_id, [*overflow, *((output or {}).get("reserves") or [])],
                         by_id, existing_ids, used_reserve_ids, start_rank, capped, cheaper)
        added = _fetch_items(conn, briefing_id, min_position=start_pos) if inserted_count else []
        remaining = count_reserves(conn, briefing_id, date)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"added": added, "remaining_reserves": remaining, "focus": focus}


def briefing(conn: sqlite3.Connection, date: str) -> dict | None:
    row = conn.execute("SELECT * FROM briefings WHERE date = ?", (date,)).fetchone()
    if row is None:
        return None
    raw = json.loads(row["raw_output"]) if row["raw_output"] else {}
    return {
        "id": row["id"],
        "date": row["date"],
        "status": row["status"],
        "available_hours": row["available_hours"],
        "focus": json.loads(row["focus"]) if row["focus"] else None,
        "summary": raw.get("summary"),
        "error": row["error"],
        "items": _fetch_items(conn, row["id"]),
    }
