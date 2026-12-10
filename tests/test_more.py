import copy
import json
import threading
import urllib.request
from pathlib import Path

import pytest

from jarvis import briefing, config, db, planner
from jarvis.ingest import ingest
from jarvis.server import App

CONFIG = Path(__file__).resolve().parent / "fixtures" / "projects.yaml"
DAY = "2026-10-11"
TG = {"chat_id": -100123, "thread_id": 16, "owner_id": 42}


@pytest.fixture
def cfg():
    return config.load(CONFIG)


def _seed_tasks(conn, cfg, count: int, project: str = "novainfo"):
    repo = "alex-dev/novainfo" if project == "novainfo" else "acme/my-lib"
    tasks = [
        {"source": "github", "external_id": f"{repo}#{n}", "container": repo,
         "title": f"Task {n}", "url": f"https://github.com/{repo}/issues/{n}",
         "source_status": "OPEN", "labels": [], "created_by": "alex-dev"}
        for n in range(1, count + 1)
    ]
    ingest(conn, cfg, {"tasks": tasks}, "2026-10-01T08:00:00+00:00")


@pytest.fixture
def conn(tmp_path, cfg):
    c = db.connect(tmp_path / "m.db")
    _seed_tasks(c, cfg, 12)
    return c


def tid(conn, ref):
    return conn.execute("SELECT id FROM tasks WHERE external_id = ?", (ref,)).fetchone()[0]


def item(task_id, executor="claude-sonnet", type_="bugfix", hours=1, rationale="r"):
    return {"task_id": task_id, "type": type_, "executor": executor, "estimate_hours": hours, "rationale": rationale}


class FakeRunner:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __call__(self, system, message, schema, model, timeout):
        ctx = json.loads(message.split("\n\n<tasks>")[0])
        tasks = json.loads(message.split("<tasks>")[1].split("</tasks>")[0])
        self.calls.append({"ctx": ctx, "tasks": tasks, "model": model})
        return self.handler(ctx, tasks, len(self.calls))


def post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Authorization": "Bearer secret"})
    with urllib.request.urlopen(req) as r:
        return json.load(r)


def msg(body, message_id, **over):
    return {"chat_id": TG["chat_id"], "thread_id": TG["thread_id"], "from_id": TG["owner_id"],
            "message_id": message_id, "text": body, **over}


def test_parse_more_words_and_alone_error(cfg):
    for word in ("avanti", "Altre!", "PROSSIME"):
        assert briefing.parse(word, cfg) == [{"cmd": "more"}], word
    with pytest.raises(briefing.ReplyError, match="va mandato da solo"):
        briefing.parse("avanti, ok", cfg)
    with pytest.raises(briefing.ReplyError, match="va mandato da solo"):
        briefing.parse("1 haiku, avanti", cfg)


def test_pop_reserves_batches_and_filters_ineligible(conn, cfg):
    output = {
        "summary": "s",
        "items": [item(tid(conn, "alex-dev/novainfo#1"))],
        "reserves": [item(tid(conn, f"alex-dev/novainfo#{n}"), rationale=f"riserva {n}") for n in range(2, 7)],
    }
    b = planner.plan(conn, cfg, DAY, available_hours=1, runner=FakeRunner(lambda *_: output))

    # Chiude #3 e mette in snooze #4: pop_reserves deve saltarli senza toccare la voce #1.
    conn.execute("UPDATE tasks SET is_open = 0 WHERE external_id = 'alex-dev/novainfo#3'")
    conn.execute("UPDATE tasks SET snoozed_until = '2026-10-20' WHERE external_id = 'alex-dev/novainfo#4'")
    conn.execute("UPDATE briefings SET status = 'confirmed' WHERE id = ?", (b,))

    conn.execute("BEGIN")
    added, remaining = briefing.pop_reserves(conn, b, DAY)
    conn.execute("COMMIT")
    assert [(i["position"], i["external_id"], i["status"]) for i in added] == [
        (2, "alex-dev/novainfo#2", "proposed"),
        (3, "alex-dev/novainfo#5", "proposed"),
        (4, "alex-dev/novainfo#6", "proposed"),
    ]
    assert remaining == 0
    row1 = conn.execute(
        "SELECT snoozed_until, skip_count, planner_excluded FROM tasks WHERE external_id = 'alex-dev/novainfo#1'"
    ).fetchone()
    assert tuple(row1) == (None, 0, 0)


def test_plan_more_excludes_existing_spills_overflow_and_respects_focus_and_budget(tmp_path, cfg):
    c = db.connect(tmp_path / "b.db")
    _seed_tasks(c, cfg, 11, project="novainfo")
    _seed_tasks(c, cfg, 2, project="my-lib")
    budget_cfg = config.Config({
        **copy.deepcopy(cfg.raw),
        "budget": {"daily_cap_usd": 5.0, "cheaper_executor": "claude-haiku"},
    })
    # Spesa giornaliera >= cap per verificare _step_down in plan_more.
    t1 = tid(c, "alex-dev/novainfo#1")
    c.execute(
        "INSERT INTO runs (task_id, executor, model, status, queued_at, finished_at, cost_usd) "
        "VALUES (?, 'claude-sonnet', 'sonnet', 'done', '2026-10-11T08:00:00+00:00', "
        "'2026-10-11T08:05:00+00:00', 6.0)",
        (t1,),
    )

    def handle(ctx, tasks, n):
        ids = sorted(t["task_id"] for t in tasks)
        if n == 1:
            return {"summary": "s", "items": [item(ids[0])], "reserves": [item(ids[1])]}
        return {
            "summary": "more",
            "items": [item(i, executor="claude-sonnet") for i in ids[:4]],
            "reserves": [item(i, executor="claude-sonnet") for i in ids[4:8]],
        }

    fake = FakeRunner(handle)
    b = planner.plan(c, budget_cfg, DAY, available_hours=2, runner=fake, focus=["novainfo"])
    # Marca usata la riserva iniziale (#2) e salta #1 (senza snooze) per simulare storia mista.
    c.execute("UPDATE briefing_reserves SET used = 1 WHERE briefing_id = ?", (b,))
    c.execute("UPDATE briefing_items SET status = 'skipped' WHERE briefing_id = ? AND position = 1", (b,))

    res = planner.plan_more(c, budget_cfg, DAY, runner=fake, batch=3)
    seen_ids = [t["task_id"] for t in fake.calls[1]["tasks"]]
    # Esclude #1 (in briefing_items) e i task di my-lib (fuori focus); #2 era usato come riserva ma non è in items.
    assert t1 not in seen_ids
    assert all(t["project"] == "novainfo" for t in fake.calls[1]["tasks"])
    assert fake.calls[1]["ctx"]["focus_projects"] == ["novainfo"]
    assert fake.calls[1]["ctx"]["daily_budget_exceeded"] is True

    assert [i["position"] for i in res["added"]] == [2, 3, 4]
    assert all(i["proposed_executor"] == "claude-haiku" and i["status"] == "proposed" for i in res["added"])
    # 1 overflow da items[3] + 4 da reserves = 5 riserve nuove, con rank > max(rank precedente=1).
    reserves = c.execute(
        "SELECT task_id, rank, used, proposed_executor FROM briefing_reserves WHERE briefing_id = ? ORDER BY rank",
        (b,),
    ).fetchall()
    assert reserves[0]["used"] == 1 and reserves[0]["rank"] == 1
    fresh = [r for r in reserves if r["used"] == 0]
    assert len(fresh) == planner.MAX_RESERVES
    assert [r["rank"] for r in fresh] == [2, 3, 4, 5, 6]
    assert all(r["proposed_executor"] == "claude-haiku" for r in fresh)
    assert res["remaining_reserves"] == planner.MAX_RESERVES


def test_plan_more_empty_and_error_and_concurrent_replan(conn, cfg):
    # 1. Nessun candidato rimasto -> 0 chiamate al modello
    calls = []

    def all_in(system, message, schema, model, timeout):
        calls.append(1)
        tasks = json.loads(message.split("<tasks>")[1].split("</tasks>")[0])
        return {"summary": "all", "items": [item(t["task_id"]) for t in tasks]}

    planner.plan(conn, cfg, DAY, available_hours=2, runner=all_in)
    assert len(calls) == 1
    res = planner.plan_more(conn, cfg, DAY, runner=all_in)
    assert res == {"added": [], "remaining_reserves": 0, "focus": None}
    assert len(calls) == 1

    # 2. Errore del planner -> briefing esistente intatto
    conn2 = db.connect(":memory:")
    _seed_tasks(conn2, cfg, 4)
    planner.plan(conn2, cfg, DAY, available_hours=1, runner=FakeRunner(
        lambda ctx, tasks, n: {"summary": "ok", "items": [item(tasks[0]["task_id"])]}
    ))
    with pytest.raises(planner.PlannerError, match="quota"):
        planner.plan_more(conn2, cfg, DAY, runner=lambda *_: (_ for _ in ()).throw(planner.PlannerError("quota")))
    assert len(planner.briefing(conn2, DAY)["items"]) == 1

    # 3. Rigenerazione concorrente mentre il planner è in volo -> BriefingLocked, nessun inserimento sporco
    def replan_midflight(system, message, schema, model, timeout):
        tasks = json.loads(message.split("<tasks>")[1].split("</tasks>")[0])
        conn2.execute("DELETE FROM briefings WHERE date = ?", (DAY,))
        return {"summary": "x", "items": [item(tasks[0]["task_id"])]}

    with pytest.raises(planner.BriefingLocked):
        planner.plan_more(conn2, cfg, DAY, runner=replan_midflight)


@pytest.fixture
def server(tmp_path, cfg):
    state = {"fail_more": False, "calls": []}

    def fake(system, message, schema, model, timeout):
        tasks = sorted(json.loads(message.split("<tasks>")[1].split("</tasks>")[0]), key=lambda t: t["task_id"])
        state["calls"].append([t["ref"] for t in tasks])
        if len(state["calls"]) == 1:
            return {
                "summary": "giornata",
                "items": [item(t["task_id"], rationale=f"item {t['ref']}") for t in tasks[:2]],
                "reserves": [item(t["task_id"], rationale=f"ris {t['ref']}") for t in tasks[2:7]],
            }
        if state["fail_more"]:
            raise planner.PlannerError("claude -p error: You've hit your session limit · resets 12:30pm")
        return {
            "summary": "altro lotto",
            "items": [item(t["task_id"], rationale=f"more {t['ref']}") for t in tasks[:3]],
            "reserves": [item(t["task_id"], rationale=f"ris2 {t['ref']}") for t in tasks[3:5]],
        }

    sent = []

    class Notifier:
        def send(self, text, thread_id=-1, reply_to=None):
            sent.append((thread_id, reply_to, text))
            return len(sent)

        def edit(self, message_id, text):
            return True

    app = App(cfg, str(tmp_path / "srv.db"), token="secret", runner=fake, telegram=TG,
              runner_token="rt", notifier=Notifier())
    _seed_tasks(app.conn, cfg, 11)
    srv = app.server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield app, state, sent, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_avanti_end_to_end_reserves_then_planner_then_empty(server):
    app, state, _, url = server
    post(f"{url}/plan", {})
    assert len(state["calls"]) == 1

    # 1° avanti: prende le prime 3 riserve (0 chiamate al planner)
    r1 = post(f"{url}/reply", msg("avanti", 101))["message"]["text"]
    assert not post(f"{url}/reply", msg("altre", 101)).get("message")  # duplicato message_id 101 ignorato
    assert r1.startswith("➕ <b>Altre 3 voci</b> (riserve del briefing)")
    assert "<b>3.</b>" in r1 and "<b>5.</b>" in r1 and "Altre 2 riserve pronte" in r1
    assert len(state["calls"]) == 1

    # 2° avanti: prende le restanti 2 riserve (ancora 0 chiamate al planner)
    r2 = post(f"{url}/reply", msg("prossime", 102))["message"]["text"]
    assert r2.startswith("➕ <b>Altre 2 voci</b> (riserve del briefing)")
    assert "<b>6.</b>" in r2 and "<b>7.</b>" in r2 and "chiederne altre al planner" in r2
    assert len(state["calls"]) == 1

    # 3° avanti: finite le riserve -> chiama il planner escludendo i 7 già proposti
    r3 = post(f"{url}/reply", msg("avanti", 103))["message"]["text"]
    assert r3.startswith("➕ <b>Altre 3 voci</b> (nuovo giro del planner)")
    assert "<b>8.</b>" in r3 and "<b>10.</b>" in r3 and "Altra 1 riserva pronta" in r3
    assert len(state["calls"]) == 2
    assert state["calls"][1] == [f"alex-dev/novainfo#{n}" for n in range(8, 12)]

    # 4° avanti: prende l'11ª dalla nuova riserva senza chiamare il planner
    r4 = post(f"{url}/reply", msg("altre", 104))["message"]["text"]
    assert r4.startswith("➕ <b>Altra 1 voce</b> (riserve del briefing)")
    assert "<b>11.</b>" in r4 and len(state["calls"]) == 2

    # 5° avanti: backlog esaurito -> messaggio vuoto senza chiamare il planner
    r5 = post(f"{url}/reply", msg("avanti", 105))["message"]["text"]
    assert r5 == "📭 Nessun altro task aperto ed eligible da proporre oggi."
    assert len(state["calls"]) == 2

    # Nessuna voce esistente è stata messa in snooze
    snoozed = app.conn.execute("SELECT COUNT(*) FROM tasks WHERE snoozed_until IS NOT NULL OR skip_count > 0").fetchone()[0]
    assert snoozed == 0


def test_avanti_after_salta_tutto_and_on_confirmed_briefing(server):
    app, _, _, url = server
    post(f"{url}/plan", {})
    post(f"{url}/reply", msg("ok", 200))
    # Confermato: avanti aggiunge voci in stato `proposed` (non eseguibili finché non le confermi)
    r = post(f"{url}/reply", msg("avanti", 201))["message"]["text"]
    assert "<b>3.</b>" in r
    assert "non approvata" in post(f"{url}/reply", msg("vai 3", 202))["message"]["text"]
    post(f"{url}/reply", msg("ok", 203))
    assert post(f"{url}/reply", msg("vai 3", 204))["message"]["text"].startswith("🚀 In coda: 3 ")

    # `salta tutto` poi `avanti`: avanza senza mettere in snooze le voci saltate
    post(f"{url}/reply", msg("salta tutto", 205))
    r2 = post(f"{url}/reply", msg("avanti", 206))["message"]["text"]
    assert "<b>6.</b>" in r2
    snoozed = app.conn.execute("SELECT COUNT(*) FROM tasks WHERE snoozed_until IS NOT NULL").fetchone()[0]
    assert snoozed == 0


def test_avanti_error_paths_lock_failure_missing_and_wrong_topic(server):
    app, state, sent, url = server

    # Senza briefing valido
    no_b = post(f"{url}/reply", msg("avanti", 300))["message"]["text"]
    assert "Nessun briefing valido per oggi" in no_b

    # Wrong topic
    ignored = post(f"{url}/reply", msg("avanti", 301, thread_id=99))
    assert ignored.get("ignored") is True and "topic 🧠 Jarvis" in sent[-1][2]

    # Briefing esistente, consumo le 5 riserve
    post(f"{url}/plan", {})
    post(f"{url}/reply", msg("avanti", 302))
    post(f"{url}/reply", msg("avanti", 303))

    # Planner bloccato (plan_lock occupato) -> avviso busy, NON more_failed
    app.plan_lock.acquire()
    try:
        busy = post(f"{url}/reply", msg("avanti", 304))["message"]["text"]
    finally:
        app.plan_lock.release()
    assert busy == "⚠️ planner già in esecuzione."

    # Errore del planner -> server.more_failed + hint, poi nuovo message_id riesce
    state["fail_more"] = True
    failed = post(f"{url}/reply", msg("avanti", 305))["message"]["text"]
    assert "⚠️ <b>Altre voci non generate</b>" in failed and "Quota di Claude esaurita" in failed
    state["fail_more"] = False
    recovered = post(f"{url}/reply", msg("avanti", 306))["message"]["text"]
    assert recovered.startswith("➕ <b>Altre 3 voci</b> (nuovo giro del planner)")


def test_github_commands_fallthrough_and_alone_error(tmp_path, cfg, server):
    from tests.test_commands import FakeGitHub  # noqa: PLC0415

    # Senza GitHub abilitato "avanti, ok" dà errore chiaro sul briefing.
    _, _, _, base_url = server
    post(f"{base_url}/plan", {})
    alone = post(f"{base_url}/reply", msg("avanti, ok", 400))["message"]["text"]
    assert "«avanti» va mandato da solo" in alone

    # Con GitHub abilitato richieste libere come "prossimi task di my-app" o "altre issue aperte?"
    # devono raggiungere l'interprete GitHub (non fermarsi sul parser del briefing).
    raw = {**copy.deepcopy(cfg.raw), "commands": {"executor": "claude-haiku", "timeout_seconds": 10,
                                                  "confirm_minutes": 5, "write_owners": ["alex-dev"]}}
    gh_cfg = config.Config(raw)
    gh = FakeGitHub()
    cmd_calls = []

    def cmd_runner(system, message, schema, model, timeout):
        cmd_calls.append(message)
        return {"action": "none", "repo": None, "issue_number": None, "title": None, "body": None,
                "labels": [], "assignees": [], "project_owner": None, "project_number": None,
                "status": None, "reply": "Richiesta ricevuta dall'interprete GitHub."}

    app = App(gh_cfg, str(tmp_path / "gh.db"), token="secret", runner=cmd_runner, telegram=TG, github=gh)
    _seed_tasks(app.conn, gh_cfg, 2)
    srv = app.server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        for mid, text in ((401, "prossimi task di my-app"), (402, "altre issue aperte?")):
            resp = post(f"{url}/reply", msg(text, mid))["message"]["text"]
            assert "Richiesta ricevuta dall'interprete GitHub." in resp
        assert len(cmd_calls) == 2 and len(gh.calls) == 2
    finally:
        srv.shutdown()
