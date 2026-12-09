import copy
import json
import subprocess
import threading
import urllib.request
from pathlib import Path

import pytest
import yaml

from jarvis import briefing, config, db, i18n, planner, runs
from jarvis.ingest import ingest
from jarvis.server import App
from runner import runner

CONFIG = Path(__file__).resolve().parent / "fixtures" / "projects.yaml"
TG = {"chat_id": -100123, "thread_id": 16, "owner_id": 42}


def _run(*args, cwd):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def cfg():
    return config.load(CONFIG)


def _with_budget(base_cfg: config.Config, budget: dict) -> config.Config:
    raw = copy.deepcopy(base_cfg.raw)
    raw["budget"] = budget
    return config.Config(raw)


def _seed_repo(tmp_path: Path) -> Path:
    remote, repo = tmp_path / "remote.git", tmp_path / "repo"
    _run("git", "init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    _run("git", "clone", "-q", str(remote), str(repo), cwd=tmp_path)
    for k, v in (("user.email", "d@example.com"), ("user.name", "Alex")):
        _run("git", "config", k, v, cwd=repo)
    (repo / "app.txt").write_text("v1\n")
    _run("git", "add", "-A", cwd=repo)
    _run("git", "commit", "-q", "-m", "init", cwd=repo)
    _run("git", "push", "-q", "origin", "main", cwd=repo)
    _run("git", "remote", "set-head", "origin", "main", cwd=repo)
    return repo


class _FakeApi:
    def __init__(self):
        self.updates = []

    def update(self, run_id, **fields):
        self.updates.append(fields)

    def log(self, run_id, lines):
        pass

    def heartbeat(self, run_id):
        return False


def test_budget_config_validation(tmp_path, cfg):
    path = tmp_path / "c.yaml"
    valid = {
        **cfg.raw,
        "budget": {
            "daily_cap_usd": 10.0,
            "cheaper_executor": "claude-haiku",
            "max_budget_usd": {"execute": 5.0, "plan": 1.0, "review": 0.75, "realign": 0.25},
        },
    }
    path.write_text(yaml.safe_dump(valid))
    loaded = config.load(path)
    assert loaded.budget == {
        "daily_cap_usd": 10.0,
        "cheaper_executor": "claude-haiku",
        "max_budget_usd": {"execute": 5.0, "plan": 1.0, "review": 0.75, "realign": 0.25},
    }

    bad_cases = [
        ({"budget": "nope"}, "mapping|oggetto"),
        ({"budget": {"daily_cap_usd": 0, "cheaper_executor": "claude-haiku"}}, "daily_cap_usd"),
        ({"budget": {"daily_cap_usd": 5}}, "cheaper_executor"),
        ({"budget": {"daily_cap_usd": 5, "cheaper_executor": "me"}}, "cheaper_executor"),
        ({"budget": {"daily_cap_usd": 5, "cheaper_executor": "missing"}}, "cheaper_executor"),
        ({"budget": {"max_budget_usd": {"unknown": 1.0}}}, "unknown"),
        ({"budget": {"max_budget_usd": {"plan": -1}}}, "plan"),
        ({"budget": {"max_budget_usd": {"execute": True}}}, "execute"),
    ]
    for patch, msg in bad_cases:
        path.write_text(yaml.safe_dump({**cfg.raw, **patch}))
        with pytest.raises(config.ConfigError, match=msg):
            config.load(path)


def test_runner_budget_flag_only_for_capable_providers():
    base_job = {
        "run_id": 7,
        "branch": "agent/7",
        "project": {"name": "novainfo", "path": "/tmp/r", "setup": None, "build": None, "test": None},
        "limits": {"agent_timeout_minutes": 10},
        "plan": {"timeout_minutes": 15},
        "budget": {"execute": 4.5, "plan": 1.25, "review": 0.75, "realign": 0.5},
    }
    claude_exec = {"name": "claude-sonnet", "cli": "claude", "model": "sonnet", "family": "anthropic"}
    agy_exec = {"name": "antigravity", "cli": "agy", "model": "gemini-3.8-flash-high", "family": "google"}
    copilot_exec = {"name": "copilot", "cli": "copilot", "model": "auto", "family": "github"}

    cmd_c = runner.agent_command({**base_job, "executor": claude_exec}, "p")
    assert "--max-budget-usd" in cmd_c and cmd_c[cmd_c.index("--max-budget-usd") + 1] == "4.5"
    plan_c = runner.plan_command({**base_job, "executor": claude_exec}, "p")
    assert "--max-budget-usd" in plan_c and plan_c[plan_c.index("--max-budget-usd") + 1] == "1.25"
    rev_c = runner.review_command(claude_exec, "p", 15, max_budget_usd=runner.budget_for(base_job, "review"))
    assert "--max-budget-usd" in rev_c and rev_c[rev_c.index("--max-budget-usd") + 1] == "0.75"

    for ex in (agy_exec, copilot_exec):
        assert "--max-budget-usd" not in runner.agent_command({**base_job, "executor": ex}, "p")
        assert "--max-budget-usd" not in runner.plan_command({**base_job, "executor": ex}, "p")
        assert "--max-budget-usd" not in runner.review_command(ex, "p", 15, max_budget_usd=0.75)

    # Older server omitting `budget` keeps commands free of budget flags
    no_budget_job = {k: v for k, v in base_job.items() if k != "budget"}
    assert "--max-budget-usd" not in runner.agent_command({**no_budget_job, "executor": claude_exec}, "p")


def test_runner_execute_and_plan_report_accumulated_cost_and_repair_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "HOOKS", tmp_path / "hooks")
    monkeypatch.setattr(runner, "LOGS", tmp_path / "logs")
    repo = _seed_repo(tmp_path)
    api = _FakeApi()
    seen_cmds = []

    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        seen_cmds.append(cmd)
        if cmd[0] == "claude" and "--tools" in cmd:  # review
            return 0, json.dumps({
                "type": "result",
                "total_cost_usd": 0.15,
                "usage": {"input_tokens": 100, "cache_read_input_tokens": 400, "output_tokens": 20},
                "structured_output": {"verdict": "ok", "summary": "ok", "issues": []},
            })
        (Path(cwd) / "app.txt").write_text("v2\n")
        return 0, json.dumps({
            "type": "result",
            "is_error": False,
            "result": "Done",
            "total_cost_usd": 0.35,
            "usage": {"input_tokens": 10, "cache_creation_input_tokens": 90, "output_tokens": 30},
        })

    def gh(cmd, cwd, timeout, env=None):
        return 0, "https://github.com/alex-dev/novainfo/pull/1\n"

    job = {
        "run_id": 7,
        "branch": "agent/7",
        "executor": {"name": "claude-sonnet", "cli": "claude", "model": "sonnet", "family": "anthropic"},
        "reviewer": {"name": "claude-haiku", "cli": "claude", "model": "haiku", "family": "google"},
        "task": {"source": "github", "external_id": "alex-dev/novainfo#31", "type": "bugfix",
                 "title": "Fix", "description": "d", "url": "https://github.com/x/y/issues/31", "labels": []},
        "project": {"name": "novainfo", "path": str(repo), "workdir": None, "setup": None,
                    "build": None, "test": None, "copy_files": []},
        "limits": {"worktrees": str(tmp_path / "wt"), "setup_timeout_minutes": 1, "agent_timeout_minutes": 1,
                   "test_timeout_minutes": 1, "stale_hours": 3},
        "budget": {"execute": 3.0, "review": 0.5, "plan": 0.8},
    }
    runner.execute(job, api, run_agent=agent, gh=gh)
    final = api.updates[-1]
    assert final["status"] == "pr_open"
    assert final["cost_usd"] == pytest.approx(0.50)
    assert final["input_tokens"] == 600
    assert final["output_tokens"] == 50
    assert seen_cmds[0][seen_cmds[0].index("--max-budget-usd") + 1] == "3"
    assert seen_cmds[1][seen_cmds[1].index("--max-budget-usd") + 1] == "0.5"

    # Subscription CLI (agy) omits cost fields cleanly
    api_agy = _FakeApi()
    agy_job = {
        **job,
        "run_id": 8,
        "branch": "agent/8",
        "executor": {"name": "antigravity", "cli": "agy", "model": "gemini-3.8-flash-high", "family": "google"},
        "reviewer": None,
    }
    runner.execute(agy_job, api_agy, run_agent=lambda cmd, *a, **kw: (
        (Path(a[0]) / "app.txt").write_text("v3\n"),
        (0, json.dumps({"status": "SUCCESS", "response": "ok", "usage": {"input_tokens": 500, "output_tokens": 10}})),
    )[1], gh=gh, usage=lambda: [])
    final_agy = api_agy.updates[-1]
    assert final_agy["status"] == "pr_open"
    assert "cost_usd" not in final_agy and "input_tokens" not in final_agy

    # Plan run reports cost and uses plan budget
    api_plan = _FakeApi()
    plan_cmds = []
    plan_job = {**job, "run_id": 9, "kind": "plan", "plan": {"timeout_minutes": 5}}
    runner.execute_plan(plan_job, api_plan, run_agent=lambda cmd, *a, **kw: (
        plan_cmds.append(cmd) or (0, json.dumps({
            "type": "result",
            "is_error": False,
            "result": "1. Read file",
            "total_cost_usd": 0.12,
            "usage": {"input_tokens": 200, "output_tokens": 40},
        }))
    ))
    assert api_plan.updates[-1]["cost_usd"] == pytest.approx(0.12)
    assert plan_cmds[0][plan_cmds[0].index("--max-budget-usd") + 1] == "0.8"

    # Repair run uses execute budget during fix round
    api_rep = _FakeApi()
    rep_cmds = []
    rep_job = {
        **job,
        "run_id": 10,
        "kind": "repair",
        "reviewer": None,
        "project": {**job["project"], "test": "test -f fixed.txt"},
        "repair": {"branch": "agent/7", "pr_url": "https://github.com/alex-dev/novainfo/pull/1", "parent_run_id": 7},
    }

    def rep_agent(cmd, cwd, *a, **kw):
        rep_cmds.append(cmd)
        (Path(cwd) / "fixed.txt").write_text("ok\n")
        return 0, json.dumps({
            "type": "result",
            "is_error": False,
            "result": "Fixed",
            "total_cost_usd": 0.2,
            "usage": {"input_tokens": 50, "output_tokens": 10},
        })

    runner.execute(rep_job, api_rep, run_agent=rep_agent, gh=gh)
    assert rep_cmds[0][rep_cmds[0].index("--max-budget-usd") + 1] == "3"
    assert api_rep.updates[-1]["cost_usd"] == pytest.approx(0.2)


def test_migration_runs_update_claim_and_daily_spend_timezone(tmp_path, cfg):
    c = db.connect(tmp_path / "m.db")
    assert c.execute("PRAGMA user_version").fetchone()[0] >= 18
    cols = {r["name"] for r in c.execute("PRAGMA table_info(runs)").fetchall()}
    assert {"cost_usd", "input_tokens", "output_tokens"} <= cols

    b_cfg = _with_budget(cfg, {"daily_cap_usd": 5.0, "cheaper_executor": "claude-haiku",
                               "max_budget_usd": {"execute": 2.5, "plan": 0.5, "review": 0.5, "realign": 0.25}})
    ingest(c, b_cfg, {"tasks": [{
        "source": "github", "external_id": "alex-dev/novainfo#1", "container": "alex-dev/novainfo",
        "title": "t1", "url": "u", "source_status": "OPEN", "labels": [], "created_by": "alex-dev",
    }, {
        "source": "github", "external_id": "alex-dev/novainfo#2", "container": "alex-dev/novainfo",
        "title": "t2", "url": "u", "source_status": "OPEN", "labels": [], "created_by": "alex-dev",
    }]}, "2026-10-01T08:00:00+00:00")
    t1 = c.execute("SELECT id FROM tasks WHERE external_id = 'alex-dev/novainfo#1'").fetchone()[0]
    t2 = c.execute("SELECT id FROM tasks WHERE external_id = 'alex-dev/novainfo#2'").fetchone()[0]

    # Backward compatible: omitted cost leaves NULL, unknown payload keys are ignored
    c.execute("INSERT INTO runs (task_id, executor, model, status, queued_at) VALUES (?, 'claude-sonnet', 'sonnet', 'queued', '2026-10-10T10:00:00+00:00')", (t1,))
    job = runs.claim(c, b_cfg)
    assert job["budget"] == {"execute": 2.5, "plan": 0.5, "review": 0.5, "realign": 0.25}
    row = runs.update(c, job["run_id"], {"status": "pr_open", "step": "pr", "future_field": "ignored"}, b_cfg)
    assert row["cost_usd"] is None and row["input_tokens"] is None and row["output_tokens"] is None

    # Valid cost stored; invalid cost rejected
    c.execute("INSERT INTO runs (task_id, executor, model, status, queued_at) VALUES (?, 'claude-sonnet', 'sonnet', 'queued', '2026-10-10T22:30:00+00:00')", (t2,))
    job2 = runs.claim(c, b_cfg)
    with pytest.raises(runs.RunError):
        runs.update(c, job2["run_id"], {"status": "running", "cost_usd": -0.1}, b_cfg)
    with pytest.raises(runs.RunError):
        runs.update(c, job2["run_id"], {"status": "running", "input_tokens": True}, b_cfg)
    row2 = runs.update(c, job2["run_id"], {"status": "done", "cost_usd": 1.75, "input_tokens": 1200, "output_tokens": 80}, b_cfg)
    assert (row2["cost_usd"], row2["input_tokens"], row2["output_tokens"]) == (1.75, 1200, 80)

    # 2026-10-10T22:30:00+00:00 is 2026-10-11 00:30 in Europe/Rome (UTC+2), so it belongs to 2026-10-11 in Rome!
    c.execute("UPDATE runs SET finished_at = '2026-10-10T22:30:00+00:00' WHERE id = ?", (job2["run_id"],))
    assert runs.daily_spend(c, "2026-10-10", b_cfg.tz) == pytest.approx(0.0)
    assert runs.daily_spend(c, "2026-10-11", b_cfg.tz) == pytest.approx(1.75)


def test_daily_cap_steps_down_planner_and_proposed_executors_preserving_project_rule(tmp_path, cfg):
    b_cfg = _with_budget(cfg, {"daily_cap_usd": 2.0, "cheaper_executor": "claude-haiku"})
    c = db.connect(tmp_path / "p.db")
    tasks = [
        {"source": "jira", "external_id": "PROJ-1", "container": "PROJ", "title": "App bug",
         "url": "u", "source_status": "To Do", "labels": ["jarvis"]},  # my-app: override bugfix -> claude-sonnet
        {"source": "github", "external_id": "alex-dev/novainfo#31", "container": "alex-dev/novainfo",
         "title": "Nova feature", "url": "u", "source_status": "OPEN", "labels": [], "created_by": "alex-dev"},
        {"source": "github", "external_id": "alex-dev/novainfo#32", "container": "alex-dev/novainfo",
         "title": "Nova refactor", "url": "u", "source_status": "OPEN", "labels": [], "created_by": "alex-dev"},
        {"source": "github", "external_id": "alex-dev/novainfo#33", "container": "alex-dev/novainfo",
         "title": "Manual task", "url": "u", "source_status": "OPEN", "labels": [], "created_by": "alex-dev"},
    ]
    ingest(c, b_cfg, {"tasks": tasks}, "2026-10-01T08:00:00+00:00")
    ids = {r["external_id"]: r["id"] for r in c.execute("SELECT id, external_id FROM tasks").fetchall()}

    seen = []

    def fake_runner(system, message, schema, model, timeout):
        seen.append({"model": model, "context": json.loads(message.split("\n\n<tasks>")[0])})
        return {
            "summary": "s",
            "items": [
                {"task_id": ids["PROJ-1"], "type": "bugfix", "executor": "claude-sonnet", "estimate_hours": 1, "rationale": "r"},
                {"task_id": ids["alex-dev/novainfo#31"], "type": "feature", "executor": "claude-sonnet", "estimate_hours": 1, "rationale": "r"},
                {"task_id": ids["alex-dev/novainfo#32"], "type": "refactor-ampio", "executor": "antigravity", "estimate_hours": 1, "rationale": "r"},
                {"task_id": ids["alex-dev/novainfo#33"], "type": "feature", "executor": "me", "estimate_hours": 1, "rationale": "r"},
            ],
        }

    # Below daily cap -> normal executors
    c.execute(
        "INSERT INTO runs (task_id, executor, model, status, queued_at, finished_at, cost_usd) "
        "VALUES (?, 'claude-sonnet', 'sonnet', 'done', '2026-10-11T08:00:00+00:00', '2026-10-11T08:10:00+00:00', 1.5)",
        (ids["alex-dev/novainfo#31"],),
    )
    planner.plan(c, b_cfg, "2026-10-11", runner=fake_runner)
    assert seen[-1]["model"] == "sonnet"
    assert "daily_budget_exceeded" not in seen[-1]["context"]
    assert seen[-1]["context"]["routing"]["bugfix"] == "claude-sonnet"
    before_items = {i["external_id"]: (i["proposed_executor"], i["decision_source"])
                    for i in planner.briefing(c, "2026-10-11")["items"]}
    assert before_items["alex-dev/novainfo#31"] == ("claude-sonnet", "planner")

    # Mid-day spend crosses cap -> regeneration steps down planner & paid planner proposals, keeps project_rule/agy/me
    c.execute(
        "INSERT INTO runs (task_id, executor, model, status, queued_at, finished_at, cost_usd) "
        "VALUES (?, 'claude-sonnet', 'sonnet', 'done', '2026-10-11T10:00:00+00:00', '2026-10-11T10:15:00+00:00', 0.75)",
        (ids["alex-dev/novainfo#31"],),
    )
    planner.plan(c, b_cfg, "2026-10-11", force=True, runner=fake_runner)
    assert seen[-1]["model"] == "haiku"
    assert seen[-1]["context"]["daily_budget_exceeded"] is True
    assert seen[-1]["context"]["routing"]["bugfix"] == "claude-haiku"
    assert seen[-1]["context"]["routing"]["refactor-ampio"] == "antigravity"
    after_items = {i["external_id"]: (i["proposed_executor"], i["decision_source"])
                   for i in planner.briefing(c, "2026-10-11")["items"]}
    assert after_items["PROJ-1"] == ("claude-sonnet", "project_rule")
    assert after_items["alex-dev/novainfo#31"] == ("claude-haiku", "planner")
    assert after_items["alex-dev/novainfo#32"] == ("antigravity", "planner")
    assert after_items["alex-dev/novainfo#33"] == ("me", "planner")


def test_briefing_shows_yesterday_spend_when_positive_and_midday_plan_endpoint(tmp_path, cfg):
    b_cfg = _with_budget(cfg, {"daily_cap_usd": 1.0, "cheaper_executor": "claude-haiku"})
    # No spend -> no spend line
    b_zero = {"date": "2026-10-12", "status": "draft", "available_hours": 3.0, "summary": "s",
              "yesterday_spend": 0.0, "items": []}
    with i18n.using("en"):
        assert "Yesterday's spend" not in briefing.render(b_zero)
        assert "Yesterday's spend: $1.25." in briefing.render({**b_zero, "yesterday_spend": 1.25})
    with i18n.using("it"):
        assert "Spesa di ieri: $0.0034." in briefing.render({**b_zero, "yesterday_spend": 0.0034})

    # End-to-end server check: yesterday spend appears on GET /briefing and POST /plan; mid-day /plan steps down
    seen_models = []

    def fake_runner(system, message, schema, model, timeout):
        seen_models.append(model)
        ids = [t["task_id"] for t in json.loads(message.split("<tasks>")[1].split("</tasks>")[0])]
        return {"summary": "ok", "items": [
            {"task_id": ids[0], "type": "feature", "executor": "claude-sonnet", "estimate_hours": 1, "rationale": "r"}
        ]}

    app = App(b_cfg, str(tmp_path / "s.db"), token="secret", runner=fake_runner, telegram=TG)
    ingest(app.conn, b_cfg, {"tasks": [{
        "source": "github", "external_id": "alex-dev/novainfo#1", "container": "alex-dev/novainfo",
        "title": "t1", "url": "https://github.com/alex-dev/novainfo/issues/1", "source_status": "OPEN",
        "labels": [], "created_by": "alex-dev",
    }]}, "2026-10-01T08:00:00+00:00")
    t1 = app.conn.execute("SELECT id FROM tasks").fetchone()[0]
    # Yesterday in Europe/Rome for 2026-10-12 is 2026-10-11 (2026-10-10T22:30+00:00 is 2026-10-11 00:30 Rome!)
    app.conn.execute(
        "INSERT INTO runs (task_id, executor, model, status, queued_at, finished_at, cost_usd) "
        "VALUES (?, 'claude-sonnet', 'sonnet', 'done', '2026-10-10T22:30:00+00:00', '2026-10-10T22:35:00+00:00', 2.4)",
        (t1,),
    )
    # Today (2026-10-12) already over cap
    app.conn.execute(
        "INSERT INTO runs (task_id, executor, model, status, queued_at, finished_at, cost_usd) "
        "VALUES (?, 'claude-sonnet', 'sonnet', 'done', '2026-10-12T09:00:00+00:00', '2026-10-12T09:05:00+00:00', 1.2)",
        (t1,),
    )
    app.today = lambda: "2026-10-12"

    srv = app.server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        req = urllib.request.Request(f"{url}/plan", data=json.dumps({"date": "2026-10-12"}).encode(),
                                     headers={"Authorization": "Bearer secret"})
        with urllib.request.urlopen(req) as r:
            plan_res = json.load(r)
        assert seen_models == ["haiku"]
        assert plan_res["items"][0]["proposed_executor"] == "claude-haiku"
        assert "Spesa di ieri: $2.40." in plan_res["message"]["text"]

        req_get = urllib.request.Request(f"{url}/briefing?date=2026-10-12", headers={"Authorization": "Bearer secret"})
        with urllib.request.urlopen(req_get) as r:
            got = json.load(r)
        assert got["yesterday_spend"] == pytest.approx(2.4)
        assert "Spesa di ieri: $2.40." in got["text"]

        # Telegram "briefing" reply uses the exact same Europe/Rome yesterday spend
        req_reply = urllib.request.Request(
            f"{url}/reply",
            data=json.dumps({**TG, "from_id": TG["owner_id"], "message_id": 101, "text": "briefing"}).encode(),
            headers={"Authorization": "Bearer secret"},
        )
        with urllib.request.urlopen(req_reply) as r:
            shown = json.load(r)
        assert "Spesa di ieri: $2.40." in shown["message"]["text"]
    finally:
        srv.shutdown()
