import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from jarvis import config, i18n, planner, runs
from jarvis.github import GitHubError
from jarvis.ingest import ingest
from jarvis.server import App

CONFIG = Path(__file__).resolve().parent / "fixtures" / "projects.yaml"
TG = {"chat_id": -100123, "thread_id": 16, "owner_id": 42}


class Notifier:
    def __init__(self):
        self.sent = []

    def send(self, text, thread_id=-1, reply_to=None):
        self.sent.append(text)
        self.last = (thread_id, reply_to)
        return True


@pytest.fixture
def server(tmp_path):
    cfg = config.load(CONFIG)

    def fake(system, message, schema, model, timeout):
        ids = [t["task_id"] for t in json.loads(message.split("<tasks>")[1].split("</tasks>")[0])]
        executors = ["claude-sonnet", "me", "antigravity"]
        return {"summary": "s", "items": [
            {"task_id": i, "type": "feature", "executor": executors[n % 3], "estimate_hours": 1, "rationale": "r"}
            for n, i in enumerate(sorted(ids))]}

    notifier = Notifier()
    app = App(cfg, str(tmp_path / "r.db"), token="secret", runner=fake, telegram=TG, runner_token="rt",
              notifier=notifier)
    tasks = [{"source": "github", "external_id": f"alex-dev/novainfo#{n}", "container": "alex-dev/novainfo",
              "title": f"t{n}", "description": f"d{n}", "url": f"https://github.com/alex-dev/novainfo/issues/{n}",
              "source_status": "OPEN", "labels": [], "created_by": "alex-dev"} for n in (1, 2, 3)]
    ingest(app.conn, cfg, {"tasks": tasks}, "2026-10-01T08:00:00+00:00")
    srv = app.server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield app, notifier, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def post(url, body, token="secret"):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {"http": e.code, **json.load(e)}


def say(url, text, message_id):
    body = {"chat_id": TG["chat_id"], "thread_id": TG["thread_id"], "from_id": TG["owner_id"],
            "message_id": message_id, "text": text}
    return post(f"{url}/reply", body)["message"]["text"]


def test_parse_go():
    assert runs.parse_go("vai 1") == {"positions": [1], "executor": None}
    assert runs.parse_go("Vai 3, 1 e 2")["positions"] == [1, 2, 3]
    assert runs.parse_go("lancia tutti") == {"positions": [], "executor": None}
    assert runs.parse_go("vai 4 agy") == {"positions": [4], "executor": "agy"}
    assert runs.parse_go("vai 4 con claude opus")["executor"] == "claude opus"
    assert runs.parse_go("vai") is None and runs.parse_go("1 sonnet") is None


def test_parse_go_base():
    assert runs.parse_go("vai 4 base:redesign") == {"positions": [4], "executor": None, "base": "redesign"}
    # il nome del branch resta com'è scritto, il resto del comando no
    assert runs.parse_go("Vai 4 agy base=Feature/X-1") == {"positions": [4], "executor": "agy", "base": "Feature/X-1"}
    assert runs.parse_go("vai tutti base: redesign")["base"] == "redesign"
    assert "base" not in runs.parse_go("vai 4 agy")
    assert runs.split_base("vai 4") == ("vai 4", None)
    assert runs.valid_base("redesign") and runs.valid_base("release/1.2-x") and runs.valid_base("upgrade/rn-0.86")
    assert not any(runs.valid_base(b) for b in ("-x", "--upload-pack=x", "a..b", "x/", "x.lock", "a b", ""))


def test_parse_go_note():
    assert runs.split_note("vai 4") == ("vai 4", None)
    assert runs.split_note("vai 4 nota: escludi i rimborsi") == ("vai 4", "escludi i rimborsi")
    assert runs.split_note("vai 4 note: exclude refunds") == ("vai 4", "exclude refunds")
    assert runs.split_note("vai 4 nota: prima riga\nseconda riga") == ("vai 4", "prima riga\nseconda riga")
    assert runs.parse_go("vai 4 nota: escludi rimborsi") == {"positions": [4], "executor": None, "note": "escludi rimborsi"}
    assert runs.parse_go("vai 4 nota: riga 1\nriga 2") == {"positions": [4], "executor": None, "note": "riga 1\nriga 2"}
    assert runs.parse_go("vai 4 agy base:develop note: v2 API") == {
        "positions": [4], "executor": "agy", "base": "develop", "note": "v2 API"
    }


def test_go_with_note_passes_user_note_to_runner(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1 nota: gestire solo rimborsi positivi", 2)
    row = app.conn.execute("SELECT owner_note, plan_note FROM runs WHERE id = 1").fetchone()
    assert row["owner_note"] == "gestire solo rimborsi positivi" and row["plan_note"] is None
    job = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert job["user_note"] == "gestire solo rimborsi positivi"


def test_note_propagates_through_approve_and_revise(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1 piano nota: priorità a backward compat", 2)

    # 1. Il plan run riceve owner_note in user_note
    job1 = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert job1["kind"] == "plan"
    assert job1["user_note"] == "priorità a backward compat"
    assert "note" not in job1["plan"]  # non è una revisione

    # Simula completamento del piano
    post(f"{url}/runner/update", {"run_id": 1, "status": "done", "step": "agent", "plan": "Piano bozza"}, token="rt")

    # 2. Revisione: modifica 1 <testo>
    say(url, "modifica 1 aggiungi gestione errori", 3)
    row2 = app.conn.execute("SELECT owner_note, plan_note FROM runs WHERE id = 2").fetchone()
    assert row2["owner_note"] == "priorità a backward compat"
    assert row2["plan_note"] == "aggiungi gestione errori"

    job2 = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert job2["user_note"] == "priorità a backward compat"
    assert job2["plan"]["note"] == "aggiungi gestione errori"  # nessun raddoppio tra owner_note e plan_note!

    post(f"{url}/runner/update", {"run_id": 2, "status": "done", "step": "agent", "plan": "Piano v2"}, token="rt")

    # 3. Approvazione: approva 2 -> parte il run agent con owner_note preservato
    say(url, "approva 2", 4)
    row3 = app.conn.execute("SELECT owner_note, plan_of FROM runs WHERE id = 3").fetchone()
    assert row3["owner_note"] == "priorità a backward compat"
    assert row3["plan_of"] == 2

    job3 = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert job3["kind"] == "agent"
    assert job3["user_note"] == "priorità a backward compat"
    assert job3["approved_plan"] == "Piano v2"


def test_note_propagates_on_quota_retry(server):
    app, notifier, url = server
    app.cfg.raw["fallbacks"] = {"claude-sonnet": ["antigravity"]}
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1 nota: attenzione ai timeout", 2)
    job = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert job["user_note"] == "attenzione ai timeout"

    # Simula rate limit failure
    post(f"{url}/runner/update", {"run_id": 1, "status": "failed", "step": "agent", "rate_limited": True,
                                  "error": "rate limit"}, token="rt")
    row2 = app.conn.execute("SELECT id, executor, owner_note FROM runs WHERE parent_run_id = 1").fetchone()
    assert row2 is not None and row2["owner_note"] == "attenzione ai timeout"
    job2 = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert job2["user_note"] == "attenzione ai timeout"


def test_needs_info_notification_strict_matching(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1", 2)
    post(f"{url}/runner/claim", {}, token="rt")

    # 1. Fallimento agente con messaggio esatto no_change e summary -> notif.needs_info con hint comandi
    post(f"{url}/runner/update", {
        "run_id": 1, "status": "failed", "step": "agent",
        "error": i18n.messages("it")["runner.err.no_change"],
        "summary": "Quale formato di risposta dobbiamo supportare?"
    }, token="rt")
    sent = notifier.sent[-1]
    assert "❓ Run #1" in sent
    assert "Quale formato di risposta dobbiamo supportare?" in sent
    assert "vai 1 nota: &lt;chiarimenti&gt;" in sent

    # 2. Errore git contenente 'no changes' ma non errore no_change -> normale notif.failed
    say(url, "vai 1", 3)
    post(f"{url}/runner/claim", {}, token="rt")
    post(f"{url}/runner/update", {
        "run_id": 2, "status": "failed", "step": "agent",
        "error": "git commit failed: no changes added to commit (use 'git add')",
        "summary": "tentativo fallito"
    }, token="rt")
    sent2 = notifier.sent[-1]
    assert "❌ Run #2" in sent2
    assert "❓ Run #2" not in sent2

    # 3. Senza briefing item associato: notif.needs_info non include il suggerimento comandi con posizione errata
    app.conn.execute("UPDATE runs SET briefing_item_id = NULL WHERE id = 1")
    app.conn.execute("UPDATE runs SET notified_status = NULL WHERE id = 1")
    run1 = app.conn.execute("SELECT * FROM runs WHERE id = 1").fetchone()
    notif_text = runs.notification(app.conn, dict(run1))
    assert "❓ Run #1" in notif_text
    assert "vai 1 nota:" not in notif_text


def test_orphaned_run_fails_on_next_claim_and_asks_owner(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1", 2)
    post(f"{url}/runner/claim", {}, token="rt")
    post(f"{url}/runner/update", {"run_id": 1, "step": "fix", "worktree_path": "/wt/novainfo-1"}, token="rt")

    # il runner si riavvia: chiede lavoro mentre il server ha ancora il run 'running'
    assert post(f"{url}/runner/claim", {}, token="rt")["run"] is None
    row = app.conn.execute("SELECT status, error FROM runs WHERE id = 1").fetchone()
    assert row["status"] == "failed" and row["error"] == i18n.t("runs.orphan_error")
    sent = notifier.sent[-1]
    assert "⚠️ Run #1" in sent and "interrotto in fix" in sent
    assert "/wt/novainfo-1" in sent
    assert "vai 1 nota: &lt;istruzioni&gt;" in sent

    # la voce è di nuovo approvata e rilanciabile
    say(url, "vai 1", 3)
    assert post(f"{url}/runner/claim", {}, token="rt")["run"] is not None


def test_base_branch_override_default_and_repair(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    assert "non valido" in say(url, "vai 1 base:-x", 2)
    queued = say(url, "vai 1 base:redesign", 3)
    assert queued.startswith("🚀 In coda: 1 novainfo#1 → claude-sonnet (base redesign)")
    job = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert job["base_branch"] == "redesign"
    post(f"{url}/runner/update", {"run_id": 1, "status": "pr_open", "step": "pr", "tests": "passed",
                                 "branch": "agent/1", "pr_url": "https://github.com/alex-dev/novainfo/pull/9"},
         token="rt")
    assert "riprendo le PR del run #1" in say(url, "ripara 1", 4)  # la riparazione eredita la base
    job = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert (job["kind"], job["base_branch"]) == ("repair", "redesign")
    post(f"{url}/runner/update", {"run_id": 2, "status": "done", "step": "pr"}, token="rt")

    # senza override vale base_branch del progetto, e viene salvata sul run
    app.cfg.raw["projects"]["novainfo"]["base_branch"] = "develop"
    say(url, "vai 3 haiku", 5)
    job = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert job["base_branch"] == "develop"
    assert app.conn.execute("SELECT base_branch FROM runs WHERE id = ?", (job["run_id"],)).fetchone()[0] == "develop"


def test_repair_of_run_without_base_keeps_the_default_base(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1", 2)
    assert post(f"{url}/runner/claim", {}, token="rt")["run"]["base_branch"] is None
    post(f"{url}/runner/update", {"run_id": 1, "status": "pr_open", "step": "pr", "tests": "passed",
                                 "branch": "agent/1", "pr_url": "https://github.com/alex-dev/novainfo/pull/9"},
         token="rt")
    app.cfg.raw["projects"]["novainfo"]["base_branch"] = "develop"  # configurato dopo l'apertura della PR
    assert "riprendo le PR del run #1" in say(url, "ripara 1", 3)
    job = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert (job["kind"], job["base_branch"]) == ("repair", None)  # la PR sta su main: non cambia base


def test_go_auto_assigns_unassigned_github_task(server):
    app, notifier, url = server
    calls = []

    class StubGH:
        def token_expiration(self):
            return None

        def add_assignees(self, repo, number, assignees):
            calls.append((repo, number, assignees))

    app.github = StubGH()
    post(f"{url}/plan", {})
    say(url, "ok", 10)
    say(url, "vai 1", 11)
    assert ("alex-dev/novainfo", 1, ["alex-dev"]) in calls
    row = app.conn.execute("SELECT assignee FROM tasks WHERE external_id = 'alex-dev/novainfo#1'").fetchone()
    assert row["assignee"] == "alex-dev"


def _stub_github(app, calls, fail=False):
    class StubGH:
        def token_expiration(self):
            return None

        def add_assignees(self, repo, number, assignees):
            if fail:
                raise GitHubError("boom")
            calls.append((repo, number, assignees))

    app.github = StubGH()


def test_go_skips_assign_when_already_assigned(server):
    app, notifier, url = server
    calls = []
    _stub_github(app, calls)
    app.conn.execute("UPDATE tasks SET assignee = 'someone' WHERE external_id = 'alex-dev/novainfo#1'")
    post(f"{url}/plan", {})
    say(url, "ok", 10)
    say(url, "vai 1", 11)
    assert calls == []


def test_go_queues_even_if_assign_fails(server):
    app, notifier, url = server
    _stub_github(app, [], fail=True)
    post(f"{url}/plan", {})
    say(url, "ok", 10)
    assert "In coda" in say(url, "vai 1", 11)
    row = app.conn.execute("SELECT assignee FROM tasks WHERE external_id = 'alex-dev/novainfo#1'").fetchone()
    assert row["assignee"] is None


def test_go_does_not_assign_on_non_writable_repo(server):
    app, notifier, url = server
    calls = []
    _stub_github(app, calls)
    app.cfg.raw["commands"]["write_owners"] = ["someone-else"]
    post(f"{url}/plan", {})
    say(url, "ok", 10)
    say(url, "vai 1", 11)
    assert calls == []


def test_full_run_flow(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    assert "non approvata" in say(url, "vai 1", 1)  # briefing non ancora confermato
    say(url, "ok", 2)
    assert "la fai tu" in say(url, "vai 2", 3)
    queued = say(url, "vai tutti", 4)
    assert queued.startswith("🚀 In coda: 1 novainfo#1 → claude-sonnet, 3 novainfo#3 → antigravity")
    assert "runner mai visto" in queued
    assert "già in coda" in say(url, "vai 1", 5)

    # il runner usa solo il suo token
    assert post(f"{url}/runner/claim", {}, token="secret")["http"] == 401
    job = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert (job["branch"], job["executor"]["cli"], job["task"]["description"]) == ("agent/1", "claude", "d1")
    assert job["task"]["type"] == "feature"  # tipo scelto dal planner
    assert job["project"]["name"] == "novainfo" and job["project"]["test"] and job["limits"]["stale_hours"] == 3
    assert runs.claim(app.conn, app.cfg) is None  # uno alla volta
    assert notifier.sent[-1].startswith("▶️ Run #1")

    post(f"{url}/runner/update", {"run_id": 1, "step": "agent"}, token="rt")
    assert "#1" in say(url, "coda", 6) and "agent" in say(url, "coda", 7)
    r = post(f"{url}/runner/update", {"run_id": 1, "status": "pr_open", "step": "pr", "tests": "passed",
                                     "pr_url": "https://github.com/alex-dev/novainfo/pull/9"}, token="rt")
    assert r == {"ok": True, "status": "pr_open", "cancel": False}
    assert "PR draft: https://github.com/alex-dev/novainfo/pull/9" in notifier.sent[-1]
    assert post(f"{url}/runner/update", {"run_id": 1, "status": "failed"}, token="rt")["http"] == 400

    job = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert job["executor"]["cli"] == "agy"
    post(f"{url}/runner/update", {"run_id": 2, "status": "failed", "step": "agent", "error": "quota",
                                 "rate_limited": True}, token="rt")
    assert "Quota di antigravity esaurita: riparte con claude-sonnet (run #3)" in notifier.sent[-1]
    job = post(f"{url}/runner/claim", {}, token="rt")["run"]  # il fallback con la controparte
    assert (job["run_id"], job["executor"]["name"], job["fallback_from"], job["reviewer"]["name"]) == (
        3, "claude-sonnet", "antigravity", "antigravity")
    post(f"{url}/runner/update", {"run_id": 3, "status": "failed", "step": "agent", "error": "quota",
                                 "rate_limited": True, "quota": [{"cli": "claude", "kind": "rate_limited"}]},
         token="rt")
    assert "Quota dell'esecutore esaurita" in notifier.sent[-1]  # mai un fallback del fallback
    assert app.conn.execute("SELECT COUNT(*) FROM quota_events WHERE run_id = 3").fetchone()[0] == 1
    post(f"{url}/runner/claim", {}, token="rt")  # niente in coda: nessun effetto
    items = {i["position"]: i["status"] for i in planner.briefing(app.conn, app.today())["items"]}
    assert items == {1: "done", 2: "approved", 3: "approved"}  # la 3 fallita si può rilanciare
    assert "esecutore sconosciuto" in say(url, "vai 3 gpt", 10)
    assert say(url, "vai 3 haiku", 8).startswith("🚀 In coda: 3 novainfo#3 → claude-haiku")
    item = planner.briefing(app.conn, app.today())["items"][2]
    assert (item["final_executor"], item["decision_source"], item["status"]) == ("claude-haiku", "telegram", "queued")
    assert "Tolti dalla coda: 1" in say(url, "svuota coda", 9)


def test_stale_run_fails(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1", 2)
    post(f"{url}/runner/claim", {}, token="rt")
    app.conn.execute("UPDATE runs SET heartbeat_at = '2020-01-01T00:00:00+00:00'")
    assert runs.expire_stale(app.conn, 3) == [1]
    assert app.conn.execute("SELECT status FROM runs WHERE id = 1").fetchone()[0] == "failed"
    assert app.conn.execute("SELECT error FROM runs WHERE id = 1").fetchone()[0] == i18n.t("runs.stale_error", hours=3)


def test_runner_routes_disabled_without_token(tmp_path):
    app = App(config.load(CONFIG), str(tmp_path / "x.db"), token="secret")
    srv = app.server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert post(f"http://127.0.0.1:{srv.server_address[1]}/runner/claim", {}, token="")["http"] == 503
    finally:
        srv.shutdown()


def test_command_in_wrong_topic_gets_a_hint(server):
    app, notifier, url = server
    body = {"chat_id": TG["chat_id"], "thread_id": None, "from_id": TG["owner_id"], "message_id": 50}
    assert post(f"{url}/reply", {**body, "text": "3 agy ok"})["ignored"]
    assert "topic 🧠 Jarvis" in notifier.sent[-1] and notifier.last == (None, 50)  # risposta in General
    post(f"{url}/reply", {**body, "message_id": 51, "text": "coda"})
    assert len(notifier.sent) == 2
    post(f"{url}/reply", {**body, "message_id": 52, "text": "ciao a tutti"})  # chiacchiere: nessun avviso
    post(f"{url}/reply", {**body, "message_id": 53, "from_id": 7, "text": "coda"})  # altri utenti: niente
    assert len(notifier.sent) == 2


def test_failed_run_sends_agent_summary(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1", 2)
    post(f"{url}/runner/claim", {}, token="rt")
    post(f"{url}/runner/update", {"run_id": 1, "status": "failed", "step": "agent",
                                 "error": "nessuna modifica: l'agente si è fermato",
                                 "summary": "Il fix è nel submodule <framework>."}, token="rt")
    assert "<b>Riepilogo dell'agente</b>\nIl fix è nel submodule &lt;framework&gt;." in notifier.sent[-1]


def test_go_with_ticket_adds_and_queues(server):
    app, notifier, url = server
    ingest(app.conn, config.load(CONFIG), {"tasks": [
        {"source": "github", "external_id": "acme/my-lib#12",
         "container": "acme/my-lib", "title": "Process death Tripo", "url": "u12",
         "source_status": "OPEN", "labels": [], "created_by": "alex-dev"}]}, "2026-10-13T08:00:00+00:00")
    post(f"{url}/plan", {})  # briefing non confermato: la voce aggiunta parte lo stesso
    r = say(url, "vai my-lib#12 sonnet", 1)
    assert r.startswith("🚀 In coda: 4 my-lib#12 → claude-sonnet")
    assert "già in coda" in say(url, "vai my-lib#12 opus", 2)
    assert "non è tra i task importati" in say(url, "vai my-lib#99 sonnet", 3)
    assert "esecutore sconosciuto" in say(url, "vai my-lib#12 gpt", 4)
    job = post(f"{url}/runner/claim", {}, token="rt")["run"]
    # il task del framework gira nel worktree dell'app, con il submodule come focus
    assert (job["task"]["external_id"], job["project"]["name"], job["focus"]) == (
        "acme/my-lib#12", "my-app", "my-lib")
    assert job["repo"] == "acme/my-app"
    assert job["submodules"][0] | {"local_path": "-"} == {
        "path": "my-lib", "project": "my-lib", "local_path": "-",
        "repo": "acme/my-lib", "test": "./gradlew formatKotlin testDebugUnitTest",
        "copy_files": ["local.properties"]}
    assert any("changelog.md" in n for n in job["project"]["agent_notes"])


def test_stop_queued_and_running(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1 3", 2)
    assert "⚠️ Runner offline (mai visto)" in say(url, "coda", 3)
    post(f"{url}/runner/claim", {}, token="rt")  # run 1 in corso, run 2 in coda
    assert "Runner offline" not in say(url, "coda", 4)
    assert say(url, "ferma 2", 5) == "⏹ Run #2 tolto dalla coda."
    assert "il runner lo interrompe" in say(url, "ferma", 6)  # senza numero: quello in corso
    assert post(f"{url}/runner/update", {"run_id": 1}, token="rt")["cancel"] is True
    post(f"{url}/runner/update", {"run_id": 1, "status": "cancelled", "step": "agent"}, token="rt")
    assert notifier.sent[-1].startswith("⏹ Run #1")
    assert "non è in corso" in say(url, "ferma 1", 7)
    items = {i["position"]: i["status"] for i in planner.briefing(app.conn, app.today())["items"]}
    assert items[1] == items[3] == "approved"


def test_pr_on_submodule_and_app(server):
    app, notifier, url = server
    ingest(app.conn, app.cfg, {"tasks": [
        {"source": "github", "external_id": "acme/my-lib#12",
         "container": "acme/my-lib", "title": "Process death", "url": "u12",
         "source_status": "OPEN", "labels": [], "created_by": "alex-dev"}]}, "2026-10-13T08:00:00+00:00")
    post(f"{url}/plan", {})
    say(url, "vai my-lib#12 sonnet", 1)
    assert "bump" not in say(url, "aiuto", 2)
    post(f"{url}/runner/claim", {}, token="rt")
    post(f"{url}/runner/update", {"run_id": 1, "status": "pr_open", "pr_url": "https://github.com/a/pull/7",
                                  "sub_pr_urls": ["https://github.com/f/pull/5"]}, token="rt")
    sent = notifier.sent[-1]
    assert sent.index("PR submodule: https://github.com/f/pull/5") < sent.index("PR app: https://github.com/a/pull/7")
    assert "prima il submodule" in sent
    assert app.conn.execute("SELECT project FROM runs WHERE id = 1").fetchone()[0] == "my-app"


def test_claude_with_exhausted_quota_starts_with_the_counterpart(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    app.conn.execute("""INSERT INTO quota_events (cli, kind, reset_at, observed_at)
                        VALUES ('claude', 'rate_limited', '2999-01-01T00:00:00+00:00', '2026-10-16T08:00:00+00:00')""")
    say(url, "vai 1", 2)
    job = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert (job["executor"]["name"], job["fallback_from"]) == ("antigravity", "claude-sonnet")
    assert "Quota di claude-sonnet ancora esaurita" in notifier.sent[-1]
    item = planner.briefing(app.conn, app.today())["items"][0]
    assert (item["final_executor"], item["decision_source"]) == ("antigravity", "quota_fallback")
    post(f"{url}/runner/update", {"run_id": 1, "status": "failed", "step": "agent", "error": "quota",
                                  "rate_limited": True}, token="rt")
    assert "Quota dell'esecutore esaurita" in notifier.sent[-1]  # niente rimbalzo verso Claude
    assert app.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1

    # reset passato (o rate limit senza orario più vecchio di un'ora): Claude torna disponibile
    app.conn.execute("UPDATE quota_events SET reset_at = '2026-01-01T00:00:00+00:00'")
    assert runs.claude_exhausted(app.conn) is None
    app.conn.execute("UPDATE quota_events SET reset_at = NULL, observed_at = '2026-01-01T00:00:00+00:00'")
    assert runs.claude_exhausted(app.conn) is None


# --- fallback ordinato (#12) ---

def _vai_1(server, chain, quota_cli=None):
    app, notifier, url = server
    app.cfg.raw["fallbacks"] = {"claude-sonnet": chain}
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    if quota_cli:
        app.conn.execute("""INSERT INTO quota_events (cli, kind, reset_at, observed_at)
                            VALUES (?, 'rate_limited', '2999-01-01T00:00:00+00:00', '2026-10-16T08:00:00+00:00')""",
                         (quota_cli,))
    say(url, "vai 1", 2)
    return app, notifier, url


def _fail(url, run_id):
    post(f"{url}/runner/update", {"run_id": run_id, "status": "failed", "step": "agent", "error": "quota",
                                  "rate_limited": True}, token="rt")


def test_fallback_walks_the_chain_in_order_and_stops_at_the_end(server):
    app, notifier, url = _vai_1(server, ["antigravity", "claude-haiku"])
    order = []
    for run_id in (1, 2, 3):
        job = post(f"{url}/runner/claim", {}, token="rt")["run"]
        order.append(job["executor"]["name"])
        _fail(url, run_id)
    assert order == ["claude-sonnet", "antigravity", "claude-haiku"]
    assert post(f"{url}/runner/claim", {}, token="rt")["run"] is None  # catena finita: nessun altro tentativo
    assert app.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 3
    assert "Quota dell'esecutore esaurita" in notifier.sent[-1]


def test_exhausted_provider_is_skipped_at_the_start_including_other_executors_of_it(server):
    app, notifier, url = _vai_1(server, ["claude-haiku", "antigravity"], quota_cli="claude")
    job = post(f"{url}/runner/claim", {}, token="rt")["run"]
    # claude-haiku usa la stessa CLI di claude-sonnet, con la quota esaurita: si salta ad antigravity
    assert (job["executor"]["name"], job["fallback_from"]) == ("antigravity", "claude-sonnet")
    _fail(url, 1)
    assert post(f"{url}/runner/claim", {}, token="rt")["run"] is None  # haiku resta da evitare


def test_fallback_chain_resolution_and_reviewer(tmp_path):
    cfg = config.load(CONFIG)
    assert cfg.fallback_chain("claude-sonnet") == ["antigravity"]  # counterparts di sempre
    assert cfg.fallback_chain("antigravity") == ["claude-sonnet"]
    assert cfg.counterpart("claude-opus") == "antigravity" and cfg.counterpart("me") is None
    cfg.raw["fallbacks"] = {"anthropic": ["claude-haiku", "antigravity"], "claude-opus": ["antigravity"]}
    assert cfg.fallback_chain("claude-sonnet") == ["claude-haiku", "antigravity"]  # chiave di famiglia
    assert cfg.fallback_chain("claude-opus") == ["antigravity"]  # l'esecutore batte la famiglia
    assert cfg.fallback_chain("claude-haiku") == ["antigravity"]  # mai se stesso
    assert cfg.counterpart("claude-sonnet") == "antigravity"  # revisore: il primo di un'altra famiglia


def test_fallbacks_are_validated(tmp_path):
    import yaml
    raw = yaml.safe_load(CONFIG.read_text())
    for bad in ({"nope": ["antigravity"]}, {"claude-sonnet": ["me"]}, {"claude-sonnet": ["antigravity", "antigravity"]},
                {"claude-sonnet": ["claude-sonnet"]}, {"claude-sonnet": "antigravity"}):
        path = tmp_path / "f.yaml"
        path.write_text(yaml.safe_dump({**raw, "fallbacks": bad}))
        with pytest.raises(config.ConfigError):
            config.load(path)
    path.write_text(yaml.safe_dump({**raw, "fallbacks": {"anthropic": ["antigravity"]}}))
    assert config.load(path).fallback_chain("claude-haiku") == ["antigravity"]


def test_quota_events_accept_any_cli_after_migration(server):
    app, _, _ = server
    app.conn.execute("INSERT INTO quota_events (cli, kind, observed_at) VALUES ('copilot', 'rate_limited', 'x')")
    assert app.conn.execute("SELECT cli FROM quota_events").fetchone()[0] == "copilot"


# --- run in parallelo ---

def _running_run(**kw):
    return {"id": 1, "kind": "agent", "project": "novainfo", "cli": "claude", "parent_run_id": None,
            "rate_limited": 0} | kw


def _queued_run(**kw):
    return {"kind": "agent", "project": "nova-news-api", "cli": "claude", "parent_run_id": None} | kw


def test_can_start_rules(tmp_path):
    cfg = config.load(CONFIG)
    cfg.raw["runner"]["max_parallel"] = 2
    assert runs.can_start(cfg, _queued_run(), []) is None
    assert runs.can_start(cfg, _queued_run(), [_running_run()]) is None
    assert runs.can_start(cfg, _queued_run(), [_running_run(), _running_run(id=2)]) == "full"
    assert runs.can_start(cfg, _queued_run(project="novainfo"), [_running_run()]) == "same_project"
    # app e submodule lavorano sugli stessi repo, in entrambe le direzioni
    assert runs.can_start(cfg, _queued_run(project="my-lib"), [_running_run(project="my-app")]) == "same_project"
    assert runs.can_start(cfg, _queued_run(project="my-app"), [_running_run(project="my-lib")]) == "same_project"
    assert runs.can_start(cfg, _queued_run(kind="realign", parent_run_id=1, cli=None),
                          [_running_run(project="orbit-be")]) == "same_parent"
    assert runs.can_start(cfg, _queued_run(), [_running_run(rate_limited=1)]) == "quota"
    assert runs.can_start(cfg, _queued_run(cli="agy"), [_running_run(rate_limited=1)]) is None
    cfg.projects["novainfo"]["parallel_safe"] = False
    assert runs.can_start(cfg, _queued_run(), [_running_run()]) == "parallel_safe"
    assert runs.can_start(cfg, _queued_run(project="novainfo"), [_running_run(project="nova-news-api")]) \
        == "parallel_safe"


def test_can_start_cli_without_concurrent_sessions(tmp_path, monkeypatch):
    cfg = config.load(CONFIG)
    cfg.raw["runner"]["max_parallel"] = 2
    from jarvis import providers
    monkeypatch.setattr(providers.get("agy"), "capabilities", frozenset({"execute"}))
    assert runs.can_start(cfg, _queued_run(cli="agy"), [_running_run(cli="agy")]) == "cli"
    assert runs.can_start(cfg, _queued_run(cli="claude"), [_running_run(cli="agy")]) is None


def test_two_runs_in_parallel_only_on_different_projects(server):
    app, notifier, url = server
    app.cfg.raw["runner"]["max_parallel"] = 2
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1 3", 2)  # stesso progetto (novainfo)
    first = post(f"{url}/runner/claim", {"active": []}, token="rt")
    assert first["run"]["run_id"] == 1 and first["max_parallel"] == 2
    second = post(f"{url}/runner/claim", {"active": [1]}, token="rt")
    assert second["run"] is None and second["max_parallel"] == 2
    assert app.conn.execute("SELECT status FROM runs WHERE id = 1").fetchone()["status"] == "running"
    assert "stesso progetto già in esecuzione" in say(url, "coda", 3)

    # il secondo task passa a un altro progetto: parte accanto al primo
    app.conn.execute("UPDATE tasks SET project = 'nova-news-api' WHERE id = (SELECT task_id FROM runs WHERE id = 2)")
    second = post(f"{url}/runner/claim", {"active": [1]}, token="rt")
    assert second["run"]["run_id"] == 2
    assert post(f"{url}/runner/claim", {"active": [1, 2]}, token="rt")["run"] is None  # posti finiti
    statuses = [r["status"] for r in app.conn.execute("SELECT status FROM runs ORDER BY id")]
    assert statuses == ["running", "running"]

    # senza numero, con due run in corso, Jarvis chiede quale
    reply = say(url, "ferma", 4)
    assert "ci sono 2 run attivi, quale?" in reply and "#1" in reply and "#2" in reply
    assert "ci sono 2 run attivi" in say(url, "log", 5)
    assert "ci sono 2 run attivi" in say(url, "segui", 6)
    assert "Run #2" in say(url, "log 2", 7)
    assert app.conn.execute("SELECT SUM(cancel_requested) AS n FROM runs").fetchone()["n"] == 0

    # il runner si riavvia e ha perso il run 2: solo quello è orfano
    post(f"{url}/runner/claim", {"active": [1]}, token="rt")
    statuses = {r["id"]: r["status"] for r in app.conn.execute("SELECT id, status FROM runs")}
    assert statuses == {1: "running", 2: "failed"}


def test_old_runner_without_active_keeps_one_run_at_a_time(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1", 2)
    claimed = post(f"{url}/runner/claim", {}, token="rt")
    assert claimed["run"]["run_id"] == 1 and claimed["max_parallel"] == 1
    post(f"{url}/runner/claim", {}, token="rt")  # un runner vecchio chiede lavoro solo quando è libero
    assert app.conn.execute("SELECT status FROM runs WHERE id = 1").fetchone()["status"] == "failed"


# --- dipendenze fra voci e "insieme" ---

def _depends(app, position, on_position):
    """La voce `position` del briefing dipende dal task della voce `on_position` (come se l'avesse detto il planner)."""
    b = planner.briefing(app.conn, app.today())
    task = app.conn.execute("SELECT task_id FROM briefing_items WHERE briefing_id = ? AND position = ?",
                            (b["id"], on_position)).fetchone()["task_id"]
    app.conn.execute("UPDATE briefing_items SET depends_on = ? WHERE briefing_id = ? AND position = ?",
                     (json.dumps([task]), b["id"], position))


def _open_pr(url, run_id, **extra):
    post(f"{url}/runner/update", {"run_id": run_id, "step": "worktree", "branch": f"agent/{run_id}"}, token="rt")
    post(f"{url}/runner/update", {"run_id": run_id, "status": "pr_open", "step": "pr",
                                 "pr_url": f"https://github.com/alex-dev/novainfo/pull/{40 + run_id}", **extra},
         token="rt")


def test_parse_go_together():
    assert runs.parse_go("vai 1 3 insieme") == {"positions": [1, 3], "executor": None, "together": True}
    assert runs.parse_go("vai insieme 1 3 agy")["executor"] == "agy"
    with i18n.using("en"):
        assert runs.parse_go("go 1 3 together")["together"] is True


def test_dependent_run_waits_then_starts_stacked_on_the_open_pr(server):
    app, notifier, url = server
    app.cfg.raw["runner"]["max_parallel"] = 2
    post(f"{url}/plan", {})
    _depends(app, 3, 1)
    assert "⛓ dopo 1" in planner_text(app)
    say(url, "ok", 1)
    say(url, "vai 3", 2)  # la dipendente prima: deve comunque aspettare la voce 1
    say(url, "vai 1", 3)
    first = post(f"{url}/runner/claim", {"active": []}, token="rt")["run"]
    assert first["run_id"] == 2  # run 1 (voce 3) aspetta la voce 1 anche se è in coda da prima
    assert "aspetta #2 (dipendenza)" in say(url, "coda", 4)
    assert post(f"{url}/runner/claim", {"active": [2]}, token="rt")["run"] is None
    _open_pr(url, 2)
    job = post(f"{url}/runner/claim", {"active": []}, token="rt")["run"]
    assert job["run_id"] == 1 and job["base_branch"] == "agent/2"
    assert job["stacked_on"] == {"run_id": 2, "pr_url": "https://github.com/alex-dev/novainfo/pull/42",
                                 "branch": "agent/2"}
    row = app.conn.execute("SELECT base_branch, depends_on_run FROM runs WHERE id = 1").fetchone()
    assert (row["base_branch"], row["depends_on_run"]) == ("agent/2", 2)


def test_dependency_with_submodule_prs_waits_for_the_merge(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    _depends(app, 3, 1)
    say(url, "ok", 1)
    say(url, "vai 1 3", 2)
    post(f"{url}/runner/claim", {"active": []}, token="rt")
    _open_pr(url, 1, sub_pr_urls=["https://github.com/alex-dev/my-lib/pull/3"])
    assert post(f"{url}/runner/claim", {"active": []}, token="rt")["run"] is None
    app.conn.execute("UPDATE runs SET status = 'done', pr_outcome = 'approved_as_is' WHERE id = 1")
    job = post(f"{url}/runner/claim", {"active": []}, token="rt")["run"]
    assert job["run_id"] == 2 and job["base_branch"] is None and "stacked_on" not in job


def test_failed_dependency_does_not_block_and_warns(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    _depends(app, 3, 1)
    say(url, "ok", 1)
    say(url, "vai 1 3", 2)
    post(f"{url}/runner/claim", {"active": []}, token="rt")
    post(f"{url}/runner/update", {"run_id": 1, "status": "failed", "step": "agent", "error": "x"}, token="rt")
    job = post(f"{url}/runner/claim", {"active": []}, token="rt")["run"]
    assert job["run_id"] == 2 and job["base_branch"] is None and "dependency_notice" not in job
    assert "dipendenza non soddisfatta (novainfo#1)" in notifier.sent[-1]


def test_together_lifts_dependency_and_same_project_but_not_parallel_safe(server):
    app, notifier, url = server
    app.cfg.raw["runner"]["max_parallel"] = 2
    post(f"{url}/plan", {})
    _depends(app, 3, 1)
    say(url, "ok", 1)
    say(url, "vai 1 3 insieme", 2)
    groups = {r["parallel_group"] for r in app.conn.execute("SELECT parallel_group FROM runs")}
    assert len(groups) == 1 and None not in groups
    assert post(f"{url}/runner/claim", {"active": []}, token="rt")["run"]["run_id"] == 1
    job = post(f"{url}/runner/claim", {"active": [1]}, token="rt")["run"]
    assert job["run_id"] == 2 and job["base_branch"] is None  # insieme: dalla base normale, niente impilamento
    # con parallel_safe: false nemmeno "insieme" basta
    post(f"{url}/runner/update", {"run_id": 2, "status": "cancelled", "step": "agent"}, token="rt")
    app.cfg.projects["novainfo"]["parallel_safe"] = False
    say(url, "vai 3", 3)
    app.conn.execute("UPDATE runs SET parallel_group = (SELECT parallel_group FROM runs WHERE id = 1) WHERE id = 3")
    assert post(f"{url}/runner/claim", {"active": [1]}, token="rt")["run"] is None


def test_merged_dependency_proposes_and_repair_rebases_the_stacked_pr(server):
    from jarvis import outcomes
    app, notifier, url = server
    app.cfg.raw["runner"]["max_parallel"] = 2
    post(f"{url}/plan", {})
    _depends(app, 3, 1)
    say(url, "ok", 1)
    say(url, "vai 1 3", 2)
    post(f"{url}/runner/claim", {"active": []}, token="rt")
    _open_pr(url, 1)
    post(f"{url}/runner/claim", {"active": []}, token="rt")
    _open_pr(url, 2)

    class GH:  # PR del run 1 mergiata, quella del run 2 ancora aperta
        def pull(self, repo, number):
            return {"state": "closed" if number == 41 else "open", "merged": number == 41,
                    "merge_commit_sha": "abc"}

        def pull_commits(self, repo, number):
            return []

        def issue(self, repo, number):
            return {"state": "closed"}

        def __getattr__(self, name):
            return lambda *a, **k: []

    messages = outcomes.refresh(app.conn, GH())
    assert any("ripara 2" in m for m in messages)
    reply = say(url, "ripara 2", 3)
    assert "ribaso sulla base normale" in reply
    job = post(f"{url}/runner/claim", {"active": []}, token="rt")["run"]
    assert job["kind"] == "repair" and job["base_branch"] is None
    assert job["repair"]["rebase"] == {"pr_number": 41, "pr_url": "https://github.com/alex-dev/novainfo/pull/41",
                                       "branch": "agent/1"}
    post(f"{url}/runner/update", {"run_id": job["run_id"], "status": "done", "step": "pr",
                                 "pr_url": "https://github.com/alex-dev/novainfo/pull/42"}, token="rt")
    assert app.conn.execute("SELECT base_branch FROM runs WHERE id = 2").fetchone()["base_branch"] is None


def planner_text(app):
    from jarvis import briefing
    return briefing.render(planner.briefing(app.conn, app.today()))


def test_stacked_plan_run_does_not_pin_the_base_of_the_approved_run(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    _depends(app, 3, 1)
    say(url, "ok", 1)
    say(url, "vai 1", 2)
    post(f"{url}/runner/claim", {"active": []}, token="rt")
    _open_pr(url, 1)
    say(url, "vai 3 piano", 3)
    plan = post(f"{url}/runner/claim", {"active": []}, token="rt")["run"]
    assert plan["kind"] == "plan" and plan["base_branch"] == "agent/1"  # il piano legge il codice impilato
    row = app.conn.execute("SELECT base_branch, depends_on_run FROM runs WHERE id = ?", (plan["run_id"],)).fetchone()
    assert (row["base_branch"], row["depends_on_run"]) == (None, None)
    post(f"{url}/runner/update", {"run_id": plan["run_id"], "status": "done", "step": "agent", "plan": "piano"},
         token="rt")
    app.conn.execute("UPDATE runs SET status = 'done', pr_outcome = 'approved_as_is' WHERE id = 1")  # mergiata nel frattempo
    say(url, f"approva {plan['run_id']}", 4)
    job = post(f"{url}/runner/claim", {"active": []}, token="rt")["run"]
    assert job["kind"] == "agent" and job["base_branch"] is None and "stacked_on" not in job


# --- mailbox fra run attivi ---

def _two_running(app, url):
    app.cfg.raw["runner"]["max_parallel"] = 2
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1 3 insieme", 2)
    post(f"{url}/runner/claim", {"active": []}, token="rt")
    post(f"{url}/runner/claim", {"active": [1]}, token="rt")


def test_mailbox_between_running_runs(server):
    app, notifier, url = server
    _two_running(app, url)
    peers = post(f"{url}/runner/peers", {"run_id": 1}, token="rt")["peers"]
    assert [p["id"] for p in peers] == [2]
    assert post(f"{url}/runner/peers", {"run_id": 1}, token="secret")["http"] == 401  # solo il token del runner

    ask = post(f"{url}/runner/message", {"from_run": 1, "to_run": 2, "body": "come si chiama? token=abc123",
                                        "ask": True}, token="rt")["id"]
    assert post(f"{url}/runner/inbox", {"run_id": 1}, token="rt")["messages"] == []
    got = post(f"{url}/runner/inbox", {"run_id": 2}, token="rt")["messages"]
    assert [(m["id"], m["from_run"], m["kind"]) for m in got] == [(ask, 1, "ask")]
    assert "abc123" not in got[0]["body"] and "***" in got[0]["body"]  # segreti tolti anche sul server
    assert post(f"{url}/runner/inbox", {"run_id": 2}, token="rt")["messages"] == []  # già letto

    # attesa incrociata: il run 2 non può a sua volta aspettare il run 1 finché non gli risponde
    crossed = post(f"{url}/runner/message", {"from_run": 2, "to_run": 1, "body": "e tu?", "ask": True}, token="rt")
    assert crossed["http"] == 409 and "attesa incrociata" in crossed["error"]
    reply = post(f"{url}/runner/message", {"from_run": 2, "reply_to": ask, "body": "parseToken"}, token="rt")["id"]
    back = post(f"{url}/runner/inbox", {"run_id": 1}, token="rt")["messages"]
    assert back[0]["reply_to"] == ask and back[0]["body"] == "parseToken" and back[0]["id"] == reply
    assert post(f"{url}/runner/message", {"from_run": 2, "to_run": 1, "body": "ora sì", "ask": True},
                token="rt")["id"]

    # l'owner vede tutto nei log di entrambi
    assert "✉️ → #2" in say(url, "log 1", 3) and "✉️ ← #1" in say(url, "log 2", 4)

    # niente messaggi verso run non in corso, a sé stessi, vuoti, o risposte a domande altrui
    post(f"{url}/runner/update", {"run_id": 2, "status": "cancelled", "step": "agent"}, token="rt")
    assert "non è in esecuzione" in post(f"{url}/runner/message", {"from_run": 1, "to_run": 2, "body": "x"},
                                          token="rt")["error"]
    assert post(f"{url}/runner/message", {"from_run": 1, "to_run": 1, "body": "x"}, token="rt")["http"] == 409
    assert post(f"{url}/runner/inbox", {"run_id": 2}, token="rt")["http"] == 409


def test_mailbox_limits(server, monkeypatch):
    app, notifier, url = server
    _two_running(app, url)
    assert post(f"{url}/runner/message", {"from_run": 1, "to_run": 2, "body": "  "}, token="rt")["http"] == 409
    assert post(f"{url}/runner/message", {"from_run": 1, "reply_to": 999, "body": "x"}, token="rt")["http"] == 409
    monkeypatch.setattr(runs, "MSG_PER_RUN", 2)
    for _ in range(2):
        post(f"{url}/runner/message", {"from_run": 1, "to_run": 2, "body": "x" * 5000}, token="rt")
    assert "limite di 2 messaggi" in post(f"{url}/runner/message", {"from_run": 1, "to_run": 2, "body": "x"},
                                           token="rt")["error"]
    assert max(len(m["body"]) for m in post(f"{url}/runner/inbox", {"run_id": 2}, token="rt")["messages"]) == 2000


# --- target mac/vps con failover (#32) ---

def _queue_one(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1", 2)
    return app


def _seen(app, runner_id, minutes_ago):
    from datetime import datetime, timedelta, timezone
    from jarvis import checks
    checks.record(app.conn, f"runner_seen:{runner_id}",
                  (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat())


def test_default_target_is_mac_so_vps_runner_does_not_claim(server):
    app = _queue_one(server)
    assert runs.claim(app.conn, app.cfg, runner_id="vps") is None
    assert runs.claim(app.conn, app.cfg, runner_id="mac")["run_id"] == 1


def test_project_target_vps_is_claimed_only_by_vps(server):
    app = _queue_one(server)
    app.cfg.projects["novainfo"]["target"] = "vps"
    assert runs.claim(app.conn, app.cfg, runner_id="mac") is None
    assert runs.claim(app.conn, app.cfg, runner_id="vps")["run_id"] == 1


def test_auto_target_goes_to_vps_only_when_mac_is_offline_past_failover(server):
    app = _queue_one(server)
    app.cfg.projects["novainfo"]["target"] = "auto"
    app.cfg.runner["failover_after_minutes"] = 5
    _seen(app, "mac", 4)  # offline per la soglia di presenza (3), ma non ancora per il failover
    assert runs.claim(app.conn, app.cfg, runner_id="vps") is None
    _seen(app, "mac", 6)
    assert runs.claim(app.conn, app.cfg, runner_id="vps")["run_id"] == 1


def test_run_override_beats_project_target(server):
    app = _queue_one(server)
    app.cfg.projects["novainfo"]["target"] = "mac"
    app.conn.execute("UPDATE runs SET target = 'vps' WHERE id = 1")
    assert runs.claim(app.conn, app.cfg, runner_id="mac") is None
    assert runs.claim(app.conn, app.cfg, runner_id="vps")["run_id"] == 1


def test_runner_claim_route_passes_runner_id_and_records_presence(server):
    app, _, url = server
    _queue_one(server)
    app.cfg.projects["novainfo"]["target"] = "vps"
    assert post(f"{url}/runner/claim", {"runner_id": "mac"}, token="rt")["run"] is None
    job = post(f"{url}/runner/claim", {"runner_id": "vps"}, token="rt")["run"]
    assert job["run_id"] == 1
    assert app.conn.execute("SELECT runner_id FROM runs WHERE id = 1").fetchone()[0] == "vps"
    from jarvis import checks
    assert checks.get(app.conn, "runner_seen:mac") and checks.get(app.conn, "runner_seen:vps")


def test_a_runner_does_not_orphan_the_other_runners_runs(server):
    app = _queue_one(server)
    app.cfg.projects["novainfo"]["target"] = "vps"
    assert runs.claim(app.conn, app.cfg, runner_id="vps")["run_id"] == 1
    assert runs.expire_orphaned(app.conn, [], "mac") == []  # il Mac non ha niente in corso: il run è del VPS
    assert runs.expire_orphaned(app.conn, [], "vps") == [1]


def test_parse_go_target():
    assert runs.parse_go("vai 4 vps") == {"positions": [4], "executor": None, "target": "vps"}
    assert runs.parse_go("vai 4 agy mac") == {"positions": [4], "executor": "agy", "target": "mac"}
    assert runs.parse_go("vai 4") == {"positions": [4], "executor": None}


def test_go_vps_sets_run_target_and_status_names_it(server):
    app, _, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    assert "In coda" in say(url, "vai 1 vps", 2)
    assert app.conn.execute("SELECT target FROM runs WHERE id = 1").fetchone()[0] == "vps"
    assert runs.claim(app.conn, app.cfg, runner_id="mac") is None
    assert runs.claim(app.conn, app.cfg, runner_id="vps")["run_id"] == 1


def _target(app, run_id):
    return app.conn.execute("SELECT target FROM runs WHERE id = ?", (run_id,)).fetchone()[0]


def test_approved_and_revised_plan_keep_the_run_target(server):
    app, _, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1 piano vps", 2)
    app.conn.execute("UPDATE runs SET status = 'done', plan_state = 'proposed' WHERE id = 1")
    runs.revise_plan(app.conn, 1, "aggiungi un test")
    assert _target(app, 2) == "vps"
    app.conn.execute("UPDATE runs SET status = 'done', plan_state = 'proposed' WHERE id = 2")
    runs.approve_plan(app.conn, 2)
    assert _target(app, 3) == "vps"


def test_quota_fallback_run_keeps_the_run_target(server):
    app, _, url = _vai_1(server, ["claude-haiku"])
    app.conn.execute("UPDATE runs SET target = 'vps'")  # solo il run: il progetto resta sul default (mac)
    post(f"{url}/runner/claim", {"runner_id": "vps"}, token="rt")
    post(f"{url}/runner/update", {"run_id": 1, "status": "failed", "step": "agent", "error": "quota",
                                  "rate_limited": True}, token="rt")
    assert _target(app, 2) == "vps"


def test_go_by_ticket_ref_keeps_the_target(server):
    app, _, url = server
    ingest(app.conn, config.load(CONFIG), {"tasks": [
        {"source": "github", "external_id": "acme/my-lib#12", "container": "acme/my-lib", "title": "x", "url": "u12",
         "source_status": "OPEN", "labels": [], "created_by": "alex-dev"}]}, "2026-10-13T08:00:00+00:00")
    post(f"{url}/plan", {})
    assert "In coda" in say(url, "vai my-lib#12 sonnet vps", 1)
    assert _target(app, 1) == "vps"


def test_split_target_only_matches_the_trailing_word():
    assert runs.split_target("vai 4 agy") == ("vai 4 agy", None)
    assert runs.split_target("vai 4 vps") == ("vai 4", "vps")
    assert runs.split_target("vai vpsx 4") == ("vai vpsx 4", None)
    assert runs.split_target("vai vps 4") == ("vai vps 4", None)  # non in coda: non è un target


def test_auto_target_edge_cases(server):
    app = _queue_one(server)
    app.cfg.projects["novainfo"]["target"] = "auto"
    assert runs.claim(app.conn, app.cfg, runner_id="vps")["run_id"] == 1  # Mac mai visto: offline, il VPS prende


def test_target_config_is_validated(tmp_path):
    import yaml
    raw = yaml.safe_load(CONFIG.read_text())
    path = tmp_path / "t.yaml"
    name = next(iter(raw["projects"]))
    bad_project = {**raw, "projects": {**raw["projects"], name: {**raw["projects"][name], "target": "cloud"}}}
    bad_alias = {**raw, "executors": {**raw["executors"], "vps": {"cli": "claude", "model": "sonnet", "family": "anthropic"}}}
    bad_failover = {**raw, "runner": {**raw.get("runner", {}), "failover_after_minutes": 0}}
    for bad in (bad_project, bad_alias, bad_failover):
        path.write_text(yaml.safe_dump(bad))
        with pytest.raises(config.ConfigError):
            config.load(path)
    ok = {**raw, "projects": {**raw["projects"], name: {**raw["projects"][name], "target": "auto"}}}
    path.write_text(yaml.safe_dump(ok))
    assert config.load(path).projects[name]["target"] == "auto"


def test_status_shows_where_a_run_goes(server):
    app, _, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1 vps", 2)
    assert "claude-sonnet@vps" in say(url, "coda", 3)


def test_vps_runner_gets_the_vps_path(server):
    app = _queue_one(server)
    project = app.cfg.projects["novainfo"]
    project["target"], project["vps_path"] = "auto", "/srv/repos/novainfo"
    _seen(app, "mac", 60)
    job = runs.claim(app.conn, app.cfg, runner_id="vps")
    assert job["project"]["path"] == "/srv/repos/novainfo"
    assert project["path"] != "/srv/repos/novainfo"  # il Mac continua a ricevere il suo


# --- permission denials (#21) ---

def test_permission_denials_stored_in_run_log_and_passed_on_go_n(server):
    app, _, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1", 2)
    post(f"{url}/runner/claim", {}, token="rt")

    # Anche con > LOG_PER_RUN righe di log nella stessa update, i denial restano in coda a run_log
    many_logs = [f"step {i}" for i in range(runs.LOG_PER_RUN + 10)]
    post(f"{url}/runner/update", {
        "run_id": 1,
        "status": "failed",
        "step": "agent",
        "error": "nessuna modifica: l'agente si è fermato",
        "log": many_logs,
        "permission_denials": [
            "Bash: git push origin main",
            "Bash: curl -H 'Authorization: Bearer tok123secret' https://x",  # gitleaks:allow
            123,  # non-stringa ignorata dal server
        ],
    }, token="rt")
    log_lines = [r["line"] for r in app.conn.execute("SELECT line FROM run_log WHERE run_id = 1 ORDER BY id").fetchall()]
    assert any("Bash: git push origin main" in line and line.startswith("🚫") for line in log_lines)
    assert all("tok123secret" not in line for line in log_lines)

    # go N successivo riceve i denial nel job
    say(url, "vai 1", 3)
    job2 = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert len(job2["denied_tools"]) == 2
    assert job2["denied_tools"][0] == "Bash: git push origin main"
    assert "tok123secret" not in job2["denied_tools"][1]


def test_permission_denials_passed_on_fallback_and_repair_and_reset_after_approved_pr(server):
    app, _, url = server
    app.cfg.raw["fallbacks"] = {"claude-sonnet": ["antigravity"]}
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1", 2)
    job1 = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert "denied_tools" not in job1

    # 1. Fallback dopo rate limit con denial
    post(f"{url}/runner/update", {
        "run_id": 1, "status": "failed", "step": "agent", "error": "quota", "rate_limited": True,
        "permission_denials": ["Bash: ./gradlew publish"],
    }, token="rt")
    job2 = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert job2["run_id"] == 2 and job2["executor"]["name"] == "antigravity"
    assert job2["denied_tools"] == ["Bash: ./gradlew publish"]

    # 2. Il fallback apre la PR ma ha colpito un altro denial -> repair lo riceve insieme al precedente
    post(f"{url}/runner/update", {
        "run_id": 2, "status": "pr_open", "step": "pr", "branch": "agent/2",
        "pr_url": "https://github.com/alex-dev/novainfo/pull/50",
        "permission_denials": ["WebFetch: https://example.com"],
    }, token="rt")
    say(url, "ripara 2", 3)
    job3 = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert job3["kind"] == "repair"
    assert job3["denied_tools"] == ["Bash: ./gradlew publish", "WebFetch: https://example.com"]
    post(f"{url}/runner/update", {"run_id": 3, "status": "done", "step": "pr"}, token="rt")

    # 3. PR mergiata (done + approved_as_is) azzera i denial per eventuali run futuri
    app.conn.execute("UPDATE runs SET status = 'done', pr_outcome = 'approved_as_is' WHERE id = 2")
    app.conn.execute("UPDATE briefing_items SET status = 'approved' WHERE briefing_id = 1 AND position = 1")
    say(url, "vai 1", 4)
    job4 = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert "denied_tools" not in job4


def test_plan_runs_never_record_or_receive_permission_denials(server):
    app, _, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1 piano", 2)
    plan_job = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert plan_job["kind"] == "plan" and "denied_tools" not in plan_job
    post(f"{url}/runner/update", {
        "run_id": 1, "status": "done", "step": "agent", "plan": "1. Edit app.txt",
        "permission_denials": ["Edit: app.txt"],
    }, token="rt")
    assert app.conn.execute("SELECT COUNT(*) FROM run_log WHERE run_id = 1 AND line LIKE '🚫%'").fetchone()[0] == 0
    say(url, "approva 1", 3)
    exec_job = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert exec_job["kind"] == "agent" and "denied_tools" not in exec_job


def test_preflight_failure_avoids_executor_and_sends_one_notice(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1", 2)
    before = len(notifier.sent)

    # Primo preflight fallito con potenziale segreto nell'errore: avvisa UNA volta (con segreto mascherato)
    res = post(f"{url}/runner/preflight", {"results": [
        {"executor": "claude-sonnet", "ok": False, "error": "login expired token sk-1234567890abcdef1234567890"},
        {"executor": "antigravity", "ok": True},
    ]}, token="rt")
    assert res == {"ok": True, "notified": 1}
    assert len(notifier.sent) == before + 1
    assert "claude-sonnet" in notifier.sent[-1] and "sk-1234567890" not in notifier.sent[-1]

    # Secondo preflight mentre è ancora rotto (anche con testo diverso): NESSUN secondo avviso
    res2 = post(f"{url}/runner/preflight", {"results": [
        {"executor": "claude-sonnet", "ok": False, "error": "login expired req=999"},
        {"executor": "antigravity", "ok": True},
    ]}, token="rt")
    assert res2 == {"ok": True, "notified": 0}
    assert len(notifier.sent) == before + 1

    # Il run evita claude-sonnet e parte con il fallback antigravity, senza sporcare rate_limit_hits
    job = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert (job["executor"]["name"], job["fallback_from"]) == ("antigravity", "claude-sonnet")
    assert "non disponibile" in notifier.sent[-1]
    row = app.conn.execute("SELECT rate_limit_hits FROM runs WHERE id = ?", (job["run_id"],)).fetchone()
    assert row["rate_limit_hits"] == 0

    # Quando claude-sonnet supera il preflight torna disponibile
    post(f"{url}/runner/preflight", {"results": [
        {"executor": "claude-sonnet", "ok": True},
        {"executor": "antigravity", "ok": True},
    ]}, token="rt")
    assert runs.preflight_failed(app.conn, "claude-sonnet") is None


def test_preflight_all_fallbacks_failed_keeps_original_executor(server):
    app, _, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1", 2)
    post(f"{url}/runner/preflight", {"results": [
        {"executor": "claude-sonnet", "ok": False, "error": "bad auth"},
        {"executor": "antigravity", "ok": False, "error": "model retired"},
    ]}, token="rt")
    job = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert job["executor"]["name"] == "claude-sonnet" and "fallback_from" not in job


def test_preflight_scoped_per_runner_and_ttl_and_replacement(server):
    app, _, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1", 2)
    # Fallimento solo sul VPS: il Mac continua a usare claude-sonnet, waiting() usa il target
    post(f"{url}/runner/preflight", {"runner_id": "vps", "results": [
        {"executor": "claude-sonnet", "ok": False, "error": "no binary"},
    ]}, token="rt")
    assert runs.preflight_failed(app.conn, "claude-sonnet", "vps") == "no binary"
    assert runs.preflight_failed(app.conn, "claude-sonnet", "mac") is None
    job_mac = runs.claim(app.conn, app.cfg, runner_id="mac")
    assert job_mac["executor"]["name"] == "claude-sonnet"

    # Voci scadute (> PREFLIGHT_TTL_HOURS) non bloccano più
    stale = {"updated_at": "2020-01-01T00:00:00+00:00",
             "failed": {"claude-sonnet": {"error": "old", "at": "2020-01-01T00:00:00+00:00"}}}
    app.conn.execute("UPDATE state SET value = ? WHERE key = 'preflight:vps'", (json.dumps(stale),))
    assert runs.preflight_failed(app.conn, "claude-sonnet", "vps") is None

    # Rimozione di un esecutore dall'elenco sostituisce l'intero set
    post(f"{url}/runner/preflight", {"runner_id": "vps", "results": [
        {"executor": "antigravity", "ok": False, "error": "agy missing"},
    ]}, token="rt")
    post(f"{url}/runner/preflight", {"runner_id": "vps", "results": []}, token="rt")
    assert runs.preflight_failed(app.conn, "antigravity", "vps") is None


def test_preflight_model_change_sends_masked_escaped_notice(server):
    _, notifier, url = server
    before = len(notifier.sent)
    res = post(f"{url}/runner/preflight", {"runner_id": "mac", "results": [
        {"executor": "antigravity", "ok": True,
         "previous_model": "gemini-4-carbon-high", "resolved_model": "gemini-5-carbon-high"},
        {"executor": "claude-sonnet", "ok": True, "previous_model": 123, "resolved_model": "sonnet"},
        {"executor": "unknown", "ok": True, "previous_model": "a", "resolved_model": "b"},
    ]}, token="rt")
    assert res == {"ok": True, "notified": 0}
    assert len(notifier.sent) == before + 1
    msg = notifier.sent[-1]
    assert "antigravity" in msg and "gemini-4-carbon-high" in msg and "gemini-5-carbon-high" in msg
    assert "claude-sonnet" not in msg and "unknown" not in msg

    # Voci ok: False non emettono avviso di cambio modello anche se portano previous/resolved
    res2 = post(f"{url}/runner/preflight", {"runner_id": "mac", "results": [
        {"executor": "claude-haiku", "ok": False, "error": "x", "previous_model": "a", "resolved_model": "b"},
    ]}, token="rt")
    assert res2 == {"ok": True, "notified": 1}
    assert len(notifier.sent) == before + 2
    assert "Modello aggiornato" not in notifier.sent[-1] and "Model updated" not in notifier.sent[-1]


def test_agent_idle_config_default_and_validation(tmp_path):
    import yaml
    cfg = config.load(CONFIG)
    assert cfg.runner["agent_idle_minutes"] == 20
    raw = yaml.safe_load(CONFIG.read_text())
    path = tmp_path / "idle.yaml"
    raw_zero = {**raw, "runner": {**raw.get("runner", {}), "agent_idle_minutes": 0}}
    path.write_text(yaml.safe_dump(raw_zero))
    assert config.load(path).runner["agent_idle_minutes"] == 0
    for bad_val in (-1, "venti", True):
        bad = {**raw, "runner": {**raw.get("runner", {}), "agent_idle_minutes": bad_val}}
        path.write_text(yaml.safe_dump(bad))
        with pytest.raises(config.ConfigError, match="agent_idle_minutes"):
            config.load(path)


def test_hung_and_failed_run_notifications_include_go_hint(server):
    app, notifier, url = server
    post(f"{url}/plan", {})
    say(url, "ok", 1)
    say(url, "vai 1", 2)
    job = post(f"{url}/runner/claim", {}, token="rt")["run"]
    assert job["limits"]["agent_idle_minutes"] == 20

    post(f"{url}/runner/update", {
        "run_id": 1, "status": "failed", "step": "agent",
        "error": "bloccato allo step agent, nessun output da 20 min",
    }, token="rt")
    sent = notifier.sent[-1]
    assert "❌ Run #1" in sent
    assert "bloccato allo step agent, nessun output da 20 min" in sent
    assert "<code>vai 1</code>" in sent

    with i18n.using("en"):
        app.conn.execute("UPDATE runs SET notified_status = NULL WHERE id = 1")
        row = app.conn.execute("SELECT * FROM runs WHERE id = 1").fetchone()
        en_msg = runs.notification(app.conn, dict(row))
        assert "❌ Run #1" in en_msg and "<code>go 1</code>" in en_msg
        app.conn.execute("UPDATE runs SET briefing_item_id = NULL, notified_status = NULL WHERE id = 1")
        row2 = app.conn.execute("SELECT * FROM runs WHERE id = 1").fetchone()
        no_item = runs.notification(app.conn, dict(row2))
        assert "❌ Run #1" in no_item and "<code>go " not in no_item

    # Un run repair fallito non suggerisce mai go/vai N (usa ripara/repair)
    app.conn.execute("UPDATE runs SET kind = 'repair', parent_run_id = 1, notified_status = NULL WHERE id = 1")
    repair_row = app.conn.execute("SELECT * FROM runs WHERE id = 1").fetchone()
    repair_msg = runs.notification(app.conn, dict(repair_row))
    assert "ripara 1" in repair_msg and "<code>vai " not in repair_msg and "<code>go " not in repair_msg
