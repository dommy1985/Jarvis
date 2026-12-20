import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from jarvis import providers
from jarvis.providers.agy import agy_last_command
from jarvis.providers.events import agy_event_lines, claude_event_lines
from runner import runner


def run(*args, cwd):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    """Repo con remote bare locale (origin/main) e un file locale da copiare nel worktree."""
    remote, repo = tmp_path / "remote.git", tmp_path / "repo"
    run("git", "init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    run("git", "clone", "-q", str(remote), str(repo), cwd=tmp_path)
    for k, v in (("user.email", "d@example.com"), ("user.name", "Alex")):
        run("git", "config", k, v, cwd=repo)
    (repo / "app.txt").write_text("v1\n")
    (repo / ".gitignore").write_text("build/\n")
    run("git", "add", "-A", cwd=repo)
    run("git", "commit", "-q", "-m", "init", cwd=repo)
    run("git", "push", "-q", "origin", "main", cwd=repo)
    run("git", "remote", "set-head", "origin", "main", cwd=repo)
    (repo / "local.properties").write_text("sdk.dir=/segreto\n")  # non tracciato, non ignorato
    return repo, remote


@pytest.fixture(autouse=True)
def hooks(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "HOOKS", tmp_path / "hooks")
    monkeypatch.setattr(runner, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(runner, "PREFLIGHT_CACHE", tmp_path / "preflight-cache.json")


class Api:
    def __init__(self, cancel_after=None):
        self.updates, self.beats, self.cancel_after = [], 0, cancel_after

    def update(self, run_id, **fields):
        self.updates.append(fields)

    def log(self, run_id, lines):
        self.logs = getattr(self, "logs", []) + list(lines)

    def heartbeat(self, run_id):
        self.beats += 1
        return self.cancel_after is not None and self.beats > self.cancel_after


def job(repo, tmp_path, **project):
    return {
        "run_id": 7, "branch": "agent/7",
        "executor": {"name": "claude-sonnet", "cli": "claude", "model": "sonnet", "family": "anthropic"},
        "task": {"source": "github", "external_id": "alex-dev/novainfo#31", "type": "bugfix",
                 "title": "Fix crash", "description": "crasha", "url": "https://github.com/x/y/issues/31", "labels": []},
        "project": {"name": "novainfo", "path": str(repo), "workdir": None, "setup": None,
                    "build": None, "test": "test -f app.txt", "copy_files": ["local.properties"], **project},
        "limits": {"worktrees": str(tmp_path / "wt"), "setup_timeout_minutes": 1, "agent_timeout_minutes": 1,
                   "test_timeout_minutes": 1, "stale_hours": 3},
    }


def fake_agent(edit=True, result="Ho corretto il crash.", is_error=False):
    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        assert env["GIT_CONFIG_VALUE_0"].endswith("hooks") and "GH_TOKEN" not in env
        assert cmd[0] == "claude" and "--permission-mode" in cmd and "<task>" in cmd[2] and "crasha" in cmd[2]
        assert (Path(cwd) / "local.properties").exists()  # file locale copiato
        if edit:
            (Path(cwd) / "app.txt").write_text("v2\n")
        return 0, json.dumps({"result": result, "is_error": is_error, "subtype": "success"})
    return agent


def fake_gh(calls):
    def gh(cmd, cwd, timeout, env=None):
        calls.append(cmd)
        return 0, "https://github.com/alex-dev/novainfo/pull/12\n"
    return gh


def push_branch(repo, name, content):
    """Branch `name` su origin con app.txt diverso da main; il repo resta su main."""
    run("git", "checkout", "-q", "-b", name, cwd=repo)
    (repo / "app.txt").write_text(content)
    run("git", "commit", "-qam", name, cwd=repo)
    run("git", "push", "-q", "origin", name, cwd=repo)
    run("git", "checkout", "-q", "main", cwd=repo)
    run("git", "fetch", "-q", cwd=repo)


def test_resolve_base(repo, tmp_path):
    repo, _ = repo
    push_branch(repo, "redesign", "redesign\n")
    assert runner.resolve_base(repo, "redesign", "worktree") == "origin/redesign"
    assert runner.resolve_base(repo, None, "worktree") == "origin/main"
    with pytest.raises(runner.StepError, match="non trovato"):
        runner.resolve_base(repo, "nope", "worktree")
    for bad in ("-x", "a..b", "x.lock"):
        with pytest.raises(runner.StepError, match="non valido"):
            runner.resolve_base(repo, bad, "worktree")


def test_execute_starts_from_base_branch_and_targets_it(repo, tmp_path):
    repo, remote = repo
    push_branch(repo, "redesign", "redesign\n")
    api, calls = Api(), []
    runner.execute({**job(repo, tmp_path), "base_branch": "redesign"}, api, run_agent=fake_agent(), gh=fake_gh(calls))
    assert api.updates[-1]["status"] == "pr_open"
    assert calls[0][calls[0].index("--base") + 1] == "redesign"  # la PR punta alla base richiesta
    parent = subprocess.run(["git", "rev-parse", "agent/7~1"], cwd=remote, capture_output=True, text=True,
                            check=True).stdout.strip()
    base = subprocess.run(["git", "rev-parse", "redesign"], cwd=remote, capture_output=True, text=True,
                          check=True).stdout.strip()
    assert parent == base  # il commit dell'agente è sopra `redesign`, non sopra main


def test_execute_fails_clearly_when_base_branch_is_missing(repo, tmp_path):
    repo, _ = repo
    api = Api()
    runner.execute({**job(repo, tmp_path), "base_branch": "nope"}, api, run_agent=fake_agent(), gh=fake_gh([]))
    final = api.updates[-1]
    assert final["status"] == "failed" and final["step"] == "worktree" and "nope" in final["error"]


def test_execute_opens_draft_pr(repo, tmp_path):
    repo, remote = repo
    api, calls = Api(), []
    runner.execute(job(repo, tmp_path), api, run_agent=fake_agent(), gh=fake_gh(calls))
    final = api.updates[-1]
    assert (final["status"], final["pr_url"], final["tests"]) == (
        "pr_open", "https://github.com/alex-dev/novainfo/pull/12", "passed")
    assert [u.get("step") for u in api.updates[:-1]] == ["worktree", "agent", "tests", "review", "push", "pr"]
    cmd = calls[0]
    assert cmd[:3] == ["gh", "pr", "create"] and "--draft" in cmd and cmd[cmd.index("--base") + 1] == "main"
    body = cmd[cmd.index("--body") + 1]
    assert "Ho corretto il crash." in body and "✅ passati" in body and "Closes alex-dev/novainfo#31" in body
    files = subprocess.run(["git", "show", "--name-only", "--format=%an|%s", "agent/7"], cwd=remote,
                           capture_output=True, text=True, check=True).stdout
    assert files.startswith("Alex|alex-dev/novainfo#31: Fix crash")
    assert "app.txt" in files and "local.properties" not in files  # il file locale non entra nel commit
    assert "Co-Authored-By" not in files
    assert not (tmp_path / "wt" / "novainfo-7").exists()  # worktree rimosso dopo la PR


def test_execute_without_changes_fails_and_keeps_worktree(repo, tmp_path):
    repo, _ = repo
    api = Api()
    runner.execute(job(repo, tmp_path), api, run_agent=fake_agent(edit=False, result="Non è chiaro cosa fare."),
                   gh=fake_gh([]))
    final = api.updates[-1]
    assert (final["status"], final["step"]) == ("failed", "agent")
    assert "nessuna modifica" in final["error"] and final["summary"] == "Non è chiaro cosa fare."
    assert (tmp_path / "wt" / "novainfo-7").exists()


def test_rate_limit_is_reported(repo, tmp_path):
    repo, _ = repo
    api = Api()
    runner.execute(job(repo, tmp_path), api, gh=fake_gh([]),
                   run_agent=fake_agent(edit=False, result="Claude usage limit reached", is_error=True))
    assert api.updates[-1]["rate_limited"] and api.updates[-1]["status"] == "failed"


def test_failed_tests_still_open_pr(repo, tmp_path):
    repo, _ = repo
    api = Api()
    runner.execute(job(repo, tmp_path, test="echo rotto && false"), api, run_agent=fake_agent(), gh=fake_gh([]))
    assert (api.updates[-1]["status"], api.updates[-1]["tests"]) == ("pr_open", "failed")


def test_secret_files_block_commit(repo, tmp_path):
    repo, _ = repo
    api = Api()

    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        (Path(cwd) / ".env").write_text("TOKEN=x\n")
        return 0, json.dumps({"result": "ok", "is_error": False})

    runner.execute(job(repo, tmp_path), api, run_agent=agent, gh=fake_gh([]))
    assert api.updates[-1]["status"] == "failed" and ".env" in api.updates[-1]["error"]


def test_command_rules_and_agy():
    assert runner.command_rules("./gradlew formatKotlin :app:testDebugUnitTest", "yarn lint && yarn test",
                                "(cd frontend && npm ci)") == [
        "Bash(./gradlew:*)", "Bash(cd:*)", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)", "Bash(git status:*)",
        "Bash(npm ci:*)", "Bash(yarn lint:*)", "Bash(yarn test:*)"]
    out = json.dumps({"status": "SUCCESS", "response": "fatto", "conversation_id": "c-1",
                      "denied_actions": [{"display_name": "RunCommand"}]})
    summary, error, limited = runner.parse_agent("agy", 1, out)
    assert error is None and "RunCommand" in summary
    assert runner.parse_agent("agy", 3, 'AGY_ERROR: {"code": "RESOURCE_EXHAUSTED"}')[2] is True
    assert runner.parse_agent("claude", 124, "")[1] == "agente oltre il tempo massimo"


def test_transient_agent_error_is_retried(repo, tmp_path, monkeypatch):
    repo, _ = repo
    monkeypatch.setattr(runner, "AGENT_RETRY_SECONDS", 0)
    api, calls = Api(), []
    good = fake_agent()

    def flaky(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        calls.append(1)
        if len(calls) == 1:
            return 3, 'AGY_ERROR: {"short_error": "request failed: read: operation timed out"}'
        return good(cmd, cwd, timeout, env)

    runner.execute(job(repo, tmp_path), api, run_agent=flaky, gh=fake_gh([]))
    assert len(calls) == 2 and api.updates[-1]["status"] == "pr_open"
    assert runner.transient('AGY_ERROR: {"retryable": true}')
    assert not runner.transient('AGY_ERROR: {"code": "RESOURCE_EXHAUSTED", "msg": "timeout"}')


def test_final_update_kept_until_delivered(tmp_path, monkeypatch):
    pending = tmp_path / "pending.jsonl"
    api = runner.Api("http://127.0.0.1:9", "t", pending=pending, retry_seconds=0)  # porta chiusa
    reconnects = []
    api.reconnect = lambda: reconnects.append(1)
    assert api.update(3, step="agent") is False and not pending.exists()  # non finale: non si salva
    assert api.update(3, status="failed", error="x") is False
    assert json.loads(pending.read_text()) == {"run_id": 3, "status": "failed", "error": "x"} and reconnects

    sent = []
    monkeypatch.setattr(api, "_post", lambda path, body: sent.append(body))
    assert api.flush_pending() is True
    assert sent == [{"run_id": 3, "status": "failed", "error": "x"}] and not pending.exists()


def test_flush_pending_false_while_outcome_undelivered(tmp_path):
    pending = tmp_path / "pending.jsonl"
    api = runner.Api("http://127.0.0.1:9", "t", pending=pending, retry_seconds=0)  # porta chiusa
    assert api.flush_pending() is True  # niente in sospeso
    api.update(3, status="failed", error="x")
    assert api.flush_pending() is False and pending.exists()  # il claim va saltato, o il run risulterebbe orfano


def test_flush_pending_skips_unreadable_line(tmp_path, monkeypatch):
    pending = tmp_path / "pending.jsonl"
    good = {"run_id": 3, "status": "failed", "error": "x"}
    pending.write_text(json.dumps(good) + "\n" + '{"run_id": 4, "stat')  # ultima riga troncata
    api = runner.Api("http://127.0.0.1:9", "t", pending=pending, retry_seconds=0)
    sent = []
    monkeypatch.setattr(api, "_post", lambda path, body: sent.append(body))
    assert api.flush_pending() is True
    assert sent == [good] and not pending.exists()
    assert pending.with_suffix(".bad").read_text() == '{"run_id": 4, "stat\n'


def test_update_after_torn_line_keeps_new_outcome_readable(tmp_path):
    pending = tmp_path / "pending.jsonl"
    pending.write_text('{"run_id": 4, "stat')  # crash a metà append
    api = runner.Api("http://127.0.0.1:9", "t", pending=pending, retry_seconds=0)
    api.update(5, status="failed", error="x")
    assert [l for l in pending.read_text().splitlines()][-1] == json.dumps({"run_id": 5, "status": "failed", "error": "x"})


def test_flush_pending_rewrites_leftovers_atomically(tmp_path, monkeypatch):
    pending = tmp_path / "pending.jsonl"
    lines = [json.dumps({"run_id": i, "status": "done"}) for i in (1, 2)]
    pending.write_text("\n".join(lines) + "\n")
    api = runner.Api("http://127.0.0.1:9", "t", pending=pending, retry_seconds=0)  # porta chiusa
    replaced = []
    real = runner.os.replace
    monkeypatch.setattr(runner.os, "replace", lambda a, b: (replaced.append((a, b)), real(a, b)))
    assert api.flush_pending() is False
    assert pending.read_text() == "\n".join(lines) + "\n"
    assert replaced and not pending.with_suffix(".tmp").exists()


def test_agy_denied_command_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr("jarvis.providers.agy.AGY_CONVERSATIONS", tmp_path)
    (tmp_path / "c-1.db").write_bytes(b'xx{"CommandLine":"git status"}yy{"CommandLine":"adb logcat \\"Tripo\\""}zz')
    out = json.dumps({"response": "", "conversation_id": "c-1", "denied_actions": [{"display_name": "RunCommand"}]})
    summary, error, _ = runner.parse_agent("agy", 1, out)
    assert error is None and '`adb logcat "Tripo"`' in summary
    assert agy_last_command("../etc") is None


def test_sh_stops_long_command_when_asked(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "CHECK_SECONDS", 0.2)
    import time
    start = time.monotonic()
    code, out = runner.sh("sleep 30 & wait", tmp_path, 60, check=lambda: True)
    assert code == 130 and "fermato da Telegram" in out and time.monotonic() - start < 10
    assert runner.sh("echo ciao", tmp_path, 10, check=lambda: True)[1].strip() == "ciao"
    assert runner.sh("sleep 5", tmp_path, 1)[0] == 124


def test_cancel_during_agent(repo, tmp_path, monkeypatch):
    repo, _ = repo
    api = Api(cancel_after=1)  # il controllo dopo il setup passa, quello durante l'agente ferma

    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        return (130, "[fermato da Telegram]") if check and check() else (0, "{}")

    runner.execute(job(repo, tmp_path), api, run_agent=agent, gh=fake_gh([]))
    assert (api.updates[-1]["status"], api.updates[-1]["step"]) == ("cancelled", "agent")
    assert not (tmp_path / "wt" / "novainfo-7").exists()
    branches = subprocess.run(["git", "branch", "--list", "agent/*"], cwd=repo, capture_output=True, text=True).stdout
    assert branches.strip() == ""


def test_agent_env_blocks_push(repo, tmp_path):
    repo, _ = repo
    (repo / "x.txt").write_text("x")
    run("git", "add", "-A", cwd=repo)
    run("git", "commit", "-q", "-m", "x", cwd=repo)
    blocked = subprocess.run(["git", "push", "origin", "HEAD:refs/heads/prova"], cwd=repo, capture_output=True,
                             text=True, env=runner.agent_env(tmp_path / "hooks"))
    assert blocked.returncode != 0 and "push disabilitato" in blocked.stderr
    assert subprocess.run(["git", "push", "-q", "origin", "HEAD:refs/heads/prova"], cwd=repo).returncode == 0


def test_submodule_change_opens_two_prs(tmp_path):
    def init(path, remote):
        run("git", "init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
        run("git", "clone", "-q", str(remote), str(path), cwd=tmp_path)
        for k, v in (("user.email", "d@example.com"), ("user.name", "Alex")):
            run("git", "config", k, v, cwd=path)

    fw, fw_remote = tmp_path / "fw", tmp_path / "fw.git"
    init(fw, fw_remote)
    (fw / "lib.txt").write_text("v1\n")
    run("git", "add", "-A", cwd=fw)
    run("git", "commit", "-q", "-m", "v1", cwd=fw)
    run("git", "push", "-q", "origin", "main", cwd=fw)
    (fw / "local.properties").write_text("sdk.dir=/segreto\n")
    app, app_remote = tmp_path / "app", tmp_path / "app.git"
    init(app, app_remote)
    (app / "app.txt").write_text("v1\n")
    run("git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(fw_remote), "framework", cwd=app)
    run("git", "add", "-A", cwd=app)
    run("git", "commit", "-q", "-m", "init", cwd=app)
    run("git", "push", "-q", "origin", "main", cwd=app)
    run("git", "remote", "set-head", "origin", "main", cwd=app)

    j = job(app, tmp_path, name="my-app", test=None, copy_files=[],
            setup="git -c protocol.file.allow=always submodule update --init")
    j.update(run_id=9, branch="agent/9", repo="x/app", focus="framework",
             task={**j["task"], "external_id": "x/fw#12", "title": "Process death"},
             submodules=[{"path": "framework", "project": "fw", "repo": "x/fw", "local_path": str(fw),
                          "test": "test -f lib.txt", "copy_files": ["local.properties"]}])

    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        assert "`framework` è un submodule" in cmd[2] and "Il task è del submodule `framework`" in cmd[2]
        (Path(cwd) / "framework" / "lib.txt").write_text("v2\n")
        (Path(cwd) / "app.txt").write_text("v2\n")
        return 0, json.dumps({"result": "Fix nel framework.", "is_error": False, "subtype": "success"})

    calls = []

    def gh(cmd, cwd, timeout, env=None):
        calls.append((cmd, Path(cwd).name))
        if cmd[2] == "edit":
            return 0, ""
        return 0, "https://github.com/x/fw/pull/5\n" if Path(cwd).name == "framework" else "https://github.com/x/app/pull/7\n"

    api = Api()
    runner.execute(j, api, run_agent=agent, gh=gh)
    final = api.updates[-1]
    assert (final["status"], final["pr_url"], final["sub_pr_urls"], final["tests"]) == (
        "pr_open", "https://github.com/x/app/pull/7", ["https://github.com/x/fw/pull/5"], "passed")
    (fw_pr, fw_dir), (app_pr, app_dir), (edit, _) = calls
    fw_body, app_body = fw_pr[fw_pr.index("--body") + 1], app_pr[app_pr.index("--body") + 1]
    assert fw_dir == "framework" and "Closes x/fw#12" in fw_body
    assert "https://github.com/x/fw/pull/5" in app_body and "Closes" not in app_body and "Ordine di merge" in app_body
    assert edit[:4] == ["gh", "pr", "edit", "https://github.com/x/fw/pull/5"]
    assert "https://github.com/x/app/pull/7" in edit[edit.index("--body") + 1]
    fw_head = subprocess.run(["git", "rev-parse", "agent/9"], cwd=fw_remote, capture_output=True,
                             text=True).stdout.strip()
    files = subprocess.run(["git", "show", "--name-only", "--format=%s", "agent/9"], cwd=fw_remote,
                           capture_output=True, text=True).stdout
    assert "lib.txt" in files and "local.properties" not in files
    tree = subprocess.run(["git", "ls-tree", "agent/9", "framework", "app.txt"], cwd=app_remote,
                          capture_output=True, text=True).stdout
    assert fw_head in tree and "app.txt" in tree
    assert not (tmp_path / "wt" / "my-app-9").exists()  # worktree con submodule rimosso


@pytest.mark.parametrize("branch_alive", [False, True])
def test_orphan_submodule_pin_moves_to_default_branch(tmp_path, branch_alive):
    def git_out(*args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True).stdout.strip()

    def init(path, remote):
        run("git", "init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
        run("git", "clone", "-q", str(remote), str(path), cwd=tmp_path)
        for k, v in (("user.email", "d@example.com"), ("user.name", "Alex")):
            run("git", "config", k, v, cwd=path)

    fw, fw_remote = tmp_path / "fw", tmp_path / "fw.git"
    init(fw, fw_remote)
    (fw / "lib.txt").write_text("v1\n")
    run("git", "add", "-A", cwd=fw)
    run("git", "commit", "-q", "-m", "v1", cwd=fw)
    run("git", "push", "-q", "origin", "main", cwd=fw)
    run("git", "checkout", "-q", "-b", "fix/x", cwd=fw)  # il lavoro pre-squash
    (fw / "lib.txt").write_text("v2\n")
    run("git", "commit", "-qam", "pre-squash", cwd=fw)
    run("git", "push", "-q", "origin", "fix/x", cwd=fw)
    pre_squash = git_out("rev-parse", "HEAD", cwd=fw)
    app, app_remote = tmp_path / "app", tmp_path / "app.git"
    init(app, app_remote)
    (app / "app.txt").write_text("v1\n")
    run("git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(fw_remote), "framework", cwd=app)
    run("git", "-C", "framework", "checkout", "-q", pre_squash, cwd=app)  # l'app punta alla commit pre-squash
    run("git", "add", "-A", cwd=app)
    run("git", "commit", "-q", "-m", "init", cwd=app)
    run("git", "push", "-q", "origin", "main", cwd=app)
    run("git", "remote", "set-head", "origin", "main", cwd=app)
    run("git", "checkout", "-q", "main", cwd=fw)
    run("git", "merge", "-q", "--squash", "fix/x", cwd=fw)  # squash merge: stesso contenuto, altra commit
    run("git", "commit", "-qm", "squash (#5)", cwd=fw)
    run("git", "push", "-q", "origin", "main", cwd=fw)
    if not branch_alive:
        run("git", "push", "-q", "origin", "--delete", "fix/x", cwd=fw)
    squash = git_out("rev-parse", "HEAD", cwd=fw)

    j = job(app, tmp_path, name="my-app", test=None, copy_files=[],
            setup="git -c protocol.file.allow=always submodule update --init")
    j.update(run_id=9, branch="agent/9", repo="x/app", focus="framework",
             task={**j["task"], "external_id": "x/fw#12", "title": "Process death"},
             submodules=[{"path": "framework", "project": "fw", "repo": "x/fw", "local_path": str(fw),
                          "test": "test -f lib.txt", "copy_files": []}])

    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        (Path(cwd) / "framework" / "lib.txt").write_text("v3\n")
        return 0, json.dumps({"result": "Fix nel framework.", "is_error": False, "subtype": "success"})

    bodies = []

    def gh(cmd, cwd, timeout, env=None):
        if cmd[2] == "create":
            bodies.append(cmd[cmd.index("--body") + 1])
        return 0, "https://github.com/x/fw/pull/5\n" if Path(cwd).name == "framework" else "https://github.com/x/app/pull/7\n"

    api = Api()
    runner.execute(j, api, run_agent=agent, gh=gh)
    assert api.updates[-1]["status"] == "pr_open"
    parent = git_out("rev-parse", "agent/9^", cwd=fw_remote)
    if branch_alive:  # lavoro non ancora mergiato: il puntatore resta
        assert parent == pre_squash and not any("non più in nessun branch" in b for b in bodies)
    else:
        assert parent == squash
        assert subprocess.run(["git", "merge-base", "--is-ancestor", pre_squash, "agent/9"], cwd=fw_remote).returncode == 1
        assert any(f"`{pre_squash[:10]}`" in b and f"`{squash[:10]}`" in b for b in bodies)


def test_agy_skip_permissions(repo, tmp_path):
    repo, _ = repo
    j = job(repo, tmp_path)
    j["executor"] = {"name": "antigravity", "cli": "agy", "model": "gemini-3.8-flash-high", "skip_permissions": True}
    cmd = runner.agent_command(j, "p")
    assert "--dangerously-skip-permissions" in cmd and "--mode" not in cmd
    assert "niente push" in runner.build_prompt(j) and "viene negato" not in runner.build_prompt(j)
    j["executor"]["skip_permissions"] = False
    assert runner.agent_command(j, "p")[5:7] == ["--mode", "accept-edits"]
    assert "`git grep`" in runner.build_prompt(j) and "viene negato" in runner.build_prompt(j)


AGY_REVIEWER = {"name": "antigravity", "cli": "agy", "model": "gemini-3.8-flash-high", "family": "google"}


def usage(gemini=0.5):
    return lambda: [{"cli": "agy", "bucket": "gemini-5h", "kind": "snapshot", "remaining_fraction": gemini,
                     "reset_at": "2026-10-16T01:00:00Z"}]


def test_review_finds_problems_and_executor_fixes_once(repo, tmp_path):
    repo, remote = repo
    j = job(repo, tmp_path)
    j.update(reviewer=AGY_REVIEWER, review={"fix_rounds": 1})
    prompts = []

    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        prompts.append((cmd[0], cmd[2]))
        if cmd[0] == "agy":  # revisore: sola lettura, sandbox, review strutturata
            assert "--sandbox" in cmd and "--json-schema" in cmd and "accept-edits" not in cmd
            assert "+v2" in cmd[2]  # il diff del lavoro è nel prompt
            review = {"verdict": "changes", "summary": "Manca un caso.",
                      "issues": [{"severity": "major", "file": "app.txt", "problem": "manca v3", "fix": "aggiungi"},
                                 {"severity": "minor", "problem": "stile"}]}
            return 0, json.dumps({"status": "SUCCESS", "response": "", "structured_output": review})
        fixing = "<review>" in cmd[2]
        (Path(cwd) / "app.txt").write_text("v3\n" if fixing else "v2\n")
        assert "Skip advisor checkpoint 3" in cmd[2]
        return 0, json.dumps({"result": "Aggiunto v3." if fixing else "Fatto v2.", "is_error": False})

    api, calls = Api(), []
    runner.execute(j, api, run_agent=agent, gh=fake_gh(calls), usage=usage())
    final = api.updates[-1]
    assert final["status"] == "pr_open" and [p[0] for p in prompts] == ["claude", "agy", "claude"]
    assert final["review"]["rounds"] == 1 and final["review"]["fix_summary"] == "Aggiunto v3."
    assert final["quota"][0]["bucket"] == "gemini-5h"
    assert [u.get("step") for u in api.updates[:-1]] == ["worktree", "agent", "tests", "review", "fix", "tests",
                                                          "push", "pr"]
    body = calls[0][calls[0].index("--body") + 1]
    assert "## Review incrociata (antigravity)" in body and "**major** `app.txt`: manca v3 → aggiungi" in body
    assert "### Correzioni dopo la review" in body and "Aggiunto v3." in body
    content = subprocess.run(["git", "show", "agent/7:app.txt"], cwd=remote, capture_output=True, text=True).stdout
    assert content == "v3\n"


def test_reviewer_edits_are_discarded_and_review_errors_do_not_block(repo, tmp_path):
    repo, remote = repo
    j = job(repo, tmp_path)
    j.update(reviewer={"name": "claude-sonnet", "cli": "claude", "model": "sonnet", "family": "anthropic"})

    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        if "--tools" in cmd:  # revisore Claude con i soli strumenti di lettura
            assert cmd[cmd.index("--tools") + 1] == "Read,Grep,Glob"
            (Path(cwd) / "app.txt").write_text("rovinato\n")
            (Path(cwd) / "nuovo.txt").write_text("x")
            return 0, json.dumps({"is_error": True, "subtype": "error", "result": "usage limit reached"})
        (Path(cwd) / "app.txt").write_text("v2\n")
        return 0, json.dumps({"result": "ok", "is_error": False})

    api, calls = Api(), []
    runner.execute(j, api, run_agent=agent, gh=fake_gh(calls))
    final = api.updates[-1]
    assert final["status"] == "pr_open" and "usage limit" in final["review"]["error"]
    assert {"cli": "claude", "kind": "rate_limited", "reset_at": None} in final["quota"]
    body = calls[0][calls[0].index("--body") + 1]
    assert "Non eseguita:" in body and "il revisore ha modificato file" in body
    files = subprocess.run(["git", "show", "--name-only", "--format=", "agent/7"], cwd=remote,
                           capture_output=True, text=True).stdout.split()
    assert files == ["app.txt"]
    assert subprocess.run(["git", "show", "agent/7:app.txt"], cwd=remote, capture_output=True,
                          text=True).stdout == "v2\n"


def test_agy_exhausted_quota_fails_before_starting(repo, tmp_path):
    repo, _ = repo
    j = job(repo, tmp_path)
    j["executor"] = {"name": "antigravity", "cli": "agy", "model": "gemini-3.8-flash-high", "family": "google"}
    api = Api()
    runner.execute(j, api, run_agent=lambda *a, **k: pytest.fail("agy non deve partire"), gh=fake_gh([]),
                   usage=usage(gemini=0))
    final = api.updates[-1]
    assert (final["status"], final["rate_limited"]) == ("failed", True) and "gemini-5h" in final["error"]
    assert [q["kind"] for q in final["quota"]] == ["snapshot", "exhausted"]


def test_agy_usage_parsing():
    out = json.dumps({"command": {"data": {"groups": [
        {"buckets": [{"id": "gemini-weekly", "remaining_fraction": 0.9, "reset_time": "t1"},
                     {"id": "gemini-5h", "remaining_fraction": 0, "reset_time": "t2"}]},
        {"buckets": [{"id": "3p-5h", "remaining_fraction": 1, "reset_time": "t3"}]}]}}})
    agy = providers.get("agy")
    buckets = agy.usage(lambda *a: (0, out))
    assert [b["bucket"] for b in buckets] == ["gemini-weekly", "gemini-5h", "3p-5h"]
    assert [b["bucket"] for b in agy.exhausted("gemini-3.8-flash-high", buckets)] == ["gemini-5h"]
    assert agy.exhausted("claude-sonnet-4.5", buckets) == []
    assert agy.usage(lambda *a: (1, "boom")) == []


def test_realign_moves_submodule_to_merged_commit(tmp_path):
    def init(path, remote):
        run("git", "init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
        run("git", "clone", "-q", str(remote), str(path), cwd=tmp_path)
        for k, v in (("user.email", "d@example.com"), ("user.name", "Alex")):
            run("git", "config", k, v, cwd=path)

    fw, fw_remote = tmp_path / "fw", tmp_path / "fw.git"
    init(fw, fw_remote)
    (fw / "lib.txt").write_text("v1\n")
    run("git", "add", "-A", cwd=fw)
    run("git", "commit", "-q", "-m", "v1", cwd=fw)
    run("git", "push", "-q", "origin", "main", cwd=fw)
    app, app_remote = tmp_path / "app", tmp_path / "app.git"
    init(app, app_remote)
    run("git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(fw_remote), "framework", cwd=app)
    run("git", "commit", "-q", "-m", "init", cwd=app)
    run("git", "push", "-q", "origin", "main", cwd=app)
    run("git", "checkout", "-q", "-b", "agent/1", cwd=app)  # PR app del run 1
    (app / "app.txt").write_text("v2\n")
    run("git", "add", "-A", cwd=app)
    run("git", "commit", "-q", "-m", "x\n\nRun Jarvis #1.", cwd=app)
    run("git", "push", "-q", "origin", "agent/1", cwd=app)
    run("git", "checkout", "-q", "main", cwd=app)
    (fw / "lib.txt").write_text("v2\n")  # lo squash merge sul framework
    run("git", "commit", "-qam", "squash (#5)", cwd=fw)
    run("git", "push", "-q", "origin", "main", cwd=fw)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=fw, capture_output=True, text=True).stdout.strip()

    j = job(app, tmp_path, name="my-app", test="test -f app.txt", copy_files=[],
            setup="git -c protocol.file.allow=always submodule update --init")
    j.update(kind="realign", run_id=2, realign={"branch": "agent/1", "pr_url": "https://github.com/x/app/pull/7",
                                                "parent_run_id": 1, "path": "framework", "sha": sha,
                                                "sub_pr": "https://github.com/x/fw/pull/5"})
    api = Api()
    runner.execute_realign(j, api)
    final = api.updates[-1]
    assert (final["status"], final["tests"], final["pr_url"]) == ("done", "passed", "https://github.com/x/app/pull/7")
    tree = subprocess.run(["git", "ls-tree", "agent/1", "framework"], cwd=app_remote, capture_output=True,
                          text=True).stdout
    log = subprocess.run(["git", "log", "-2", "--format=%s", "agent/1"], cwd=app_remote, capture_output=True,
                         text=True).stdout.splitlines()
    assert sha in tree and log == [f"Realign framework to merged {sha[:10]}", "x"]
    assert not (tmp_path / "wt" / "my-app-2").exists()


JUNIT = """<testsuite><testcase classname="co.acme.TaxiHomeViewModelTest" name="noTaxiFound">
<failure message="expected NoTaxiFound but was ScheduledBookingUnavailable">trace</failure></testcase>
<testcase classname="co.acme.TaxiHomeViewModelTest" name="ok"/></testsuite>"""


def test_failed_tests_trigger_fix_round_and_agy_retries_after_denied_command(repo, tmp_path, monkeypatch):
    repo, remote = repo
    monkeypatch.setattr(runner, "LOGS", tmp_path / "logs")
    j = job(repo, tmp_path, test="test \"$(cat app.txt)\" = v3 || "
            "(mkdir -p m/build/test-results/t && printf '%s' \"$JUNIT\" > m/build/test-results/t/TEST-x.xml; false)")
    monkeypatch.setenv("JUNIT", JUNIT)
    j.update(reviewer=AGY_REVIEWER, review={"fix_rounds": 1})
    seen = []

    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        seen.append(cmd[0])
        if cmd[0] == "agy":
            assert "co.acme.TaxiHomeViewModelTest.noTaxiFound: expected NoTaxiFound" in cmd[2]
            if seen.count("agy") == 1:  # primo tentativo: comando negato, niente review
                return 0, json.dumps({"status": "SUCCESS", "response": "", "denied_actions": [{"x": 1}]})
            assert "comando di shell negato" in cmd[2]
            return 0, json.dumps({"structured_output": {"verdict": "ok", "summary": "Va bene.", "issues": []}})
        if "<review>" in cmd[2]:
            assert '"test_falliti"' in cmd[2] and "noTaxiFound" in cmd[2]
            (Path(cwd) / "app.txt").write_text("v3\n")
            return 0, json.dumps({"result": "Aggiornato il test.", "is_error": False})
        (Path(cwd) / "app.txt").write_text("v2\n")
        return 0, json.dumps({"result": "Fatto.", "is_error": False})

    api, calls = Api(), []
    runner.execute(j, api, run_agent=agent, gh=fake_gh(calls), usage=usage())
    final = api.updates[-1]
    assert seen == ["claude", "agy", "agy", "claude"]
    assert (final["status"], final["tests"], final["review"]["rounds"]) == ("pr_open", "passed", 1)
    assert (tmp_path / "logs" / "run-7-review-1.txt").exists() and (tmp_path / "logs" / "run-7-fix-1.txt").exists()
    body = calls[0][calls[0].index("--body") + 1]
    assert "Aggiornato il test." in body and "✅ passati" in body


def test_failed_tests_without_reviewer_still_get_a_fix(repo, tmp_path, monkeypatch):
    repo, _ = repo
    monkeypatch.setattr(runner, "LOGS", tmp_path / "logs")
    j = job(repo, tmp_path, test='test "$(cat app.txt)" = v3')

    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        fixing = "<review>" in cmd[2]
        (Path(cwd) / "app.txt").write_text("v3\n" if fixing else "v2\n")
        return 0, json.dumps({"result": "Corretto." if fixing else "Fatto.", "is_error": False})

    api, calls = Api(), []
    runner.execute(j, api, run_agent=agent, gh=fake_gh(calls))
    assert api.updates[-1]["tests"] == "passed"
    assert "## Correzioni dopo i test falliti" in calls[0][calls[0].index("--body") + 1]


def test_repair_fixes_tests_on_the_existing_branches(tmp_path):
    def init(path, remote):
        run("git", "init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
        run("git", "clone", "-q", str(remote), str(path), cwd=tmp_path)
        for k, v in (("user.email", "d@example.com"), ("user.name", "Alex")):
            run("git", "config", k, v, cwd=path)

    fw, fw_remote = tmp_path / "fw", tmp_path / "fw.git"
    init(fw, fw_remote)
    (fw / "lib.txt").write_text("v1\n")
    run("git", "add", "-A", cwd=fw)
    run("git", "commit", "-q", "-m", "v1", cwd=fw)
    run("git", "push", "-q", "origin", "main", cwd=fw)
    run("git", "checkout", "-q", "-b", "agent/10", cwd=fw)  # PR del framework del run 10
    (fw / "lib.txt").write_text("v2\n")
    run("git", "commit", "-qam", "fix\n\nRun Jarvis #10.", cwd=fw)
    run("git", "push", "-q", "origin", "agent/10", cwd=fw)
    app, app_remote = tmp_path / "app", tmp_path / "app.git"
    init(app, app_remote)
    run("git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(fw_remote), "framework", cwd=app)
    run("git", "-C", "framework", "checkout", "-q", "main", cwd=app)
    run("git", "add", "-A", cwd=app)
    run("git", "commit", "-q", "-m", "init", cwd=app)
    run("git", "push", "-q", "origin", "main", cwd=app)
    run("git", "remote", "set-head", "origin", "main", cwd=app)
    run("git", "checkout", "-q", "-b", "agent/10", cwd=app)  # PR app del run 10, puntatore su agent/10
    run("git", "-C", "framework", "fetch", "-q", "origin", "agent/10", cwd=app)
    run("git", "-C", "framework", "checkout", "-q", "FETCH_HEAD", cwd=app)
    run("git", "add", "framework", cwd=app)
    run("git", "commit", "-q", "-m", "x\n\nRun Jarvis #10.", cwd=app)
    run("git", "push", "-q", "origin", "agent/10", cwd=app)
    run("git", "checkout", "-q", "main", cwd=app)

    fw_pr, app_pr = "https://github.com/x/fw/pull/5", "https://github.com/x/app/pull/7"
    j = job(app, tmp_path, name="my-app", test=None, copy_files=[],
            setup="git -c protocol.file.allow=always submodule update --init")
    j.update(kind="repair", run_id=11, branch="agent/11", repo="x/app", reviewer=AGY_REVIEWER,
             repair={"branch": "agent/10", "pr_url": app_pr, "parent_run_id": 10, "sub_pr_urls": [fw_pr]},
             submodules=[{"path": "framework", "project": "fw", "repo": "x/fw", "local_path": str(fw),
                          "test": 'test "$(cat lib.txt)" = v3', "copy_files": []}])
    seen = []

    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        seen.append(cmd[0])
        if cmd[0] == "agy":
            assert "-v1" in cmd[2] and "+v3" in cmd[2]  # review di tutto il lavoro, dal commit di base
            return 0, json.dumps({"structured_output": {"verdict": "ok", "summary": "Ok.", "issues": []}})
        assert '"test_falliti"' in cmd[2]
        (Path(cwd) / "framework" / "lib.txt").write_text("v3\n")
        return 0, json.dumps({"result": "Test sistemato.", "is_error": False})

    calls = []

    def gh(cmd, cwd, timeout, env=None):
        calls.append(cmd)
        return 0, ""

    api = Api()
    runner.execute(j, api, run_agent=agent, gh=gh, usage=usage())
    final = api.updates[-1]
    assert (final["status"], final["tests"], final["pr_url"], final["sub_pr_urls"]) == (
        "done", "passed", app_pr, [fw_pr]), final
    assert seen == ["claude", "agy"]  # niente lavoro da capo: prima la correzione dei test, poi la review
    assert [c[:4] for c in calls] == [["gh", "pr", "comment", fw_pr], ["gh", "pr", "comment", app_pr]]
    assert "Test sistemato." in calls[0][-1] and "✅ passati" in calls[0][-1]
    fw_head = subprocess.run(["git", "rev-parse", "agent/10"], cwd=fw_remote, capture_output=True,
                             text=True).stdout.strip()
    assert subprocess.run(["git", "show", "agent/10:lib.txt"], cwd=fw_remote, capture_output=True,
                          text=True).stdout == "v3\n"
    tree = subprocess.run(["git", "ls-tree", "agent/10", "framework"], cwd=app_remote, capture_output=True,
                          text=True).stdout
    assert fw_head in tree
    assert not (tmp_path / "wt" / "my-app-11").exists()

    # di nuovo: test ok e review ok, niente da pushare
    calls.clear()
    j["run_id"] = 12
    runner.execute(j, Api(), run_agent=agent, gh=gh, usage=usage())
    assert len(calls) == 2 and "Nessuna modifica necessaria" in calls[1][-1]
    assert subprocess.run(["git", "rev-parse", "agent/10"], cwd=fw_remote, capture_output=True,
                          text=True).stdout.strip() == fw_head


def test_review_has_its_own_timeout():
    cmd = runner.review_command(AGY_REVIEWER, "p", 15)
    assert cmd[cmd.index("--print-timeout") + 1] == "15m"
    assert runner.parse_review("agy", 124, "")[1] == "revisore oltre il tempo massimo"


def test_claude_quota_messages_are_recognised():
    assert runner.parse_agent("claude", 1, "Claude AI usage limit reached|1760000000\n")[2]
    short = json.dumps({"result": "You've hit your limit · resets 3pm (Europe/Rome)", "is_error": False})
    summary, error, limited = runner.parse_agent("claude", 0, short)
    assert limited and error.startswith("claude: You've hit your limit")
    long = json.dumps({"result": "Ho aggiunto il messaggio 'usage limit reached' alla UI. " * 10, "is_error": False})
    assert runner.parse_agent("claude", 0, long)[1:] == (None, False)

    now = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)  # 14:00 a Roma
    assert runner.claude_reset("limit reached|1760000000") == "2025-10-09T08:53:20+00:00"
    assert runner.claude_reset("resets 3pm (Europe/Rome)", now) == "2026-10-16T13:00:00+00:00"
    assert runner.claude_reset("resets 1:30pm (Europe/Rome)", now) == "2026-10-17T11:30:00+00:00"  # domani
    assert runner.claude_reset("resets Oct 20") is None
    assert runner.rate_limit_event("agy", "resets 3pm") == {"cli": "agy", "kind": "rate_limited", "reset_at": None}


def test_repair_passes_pr_comments_and_ci_to_the_executor(repo, tmp_path):
    repo, remote = repo
    run("git", "checkout", "-q", "-b", "agent/10", cwd=repo)
    (repo / "app.txt").write_text("v2\n")
    run("git", "commit", "-qam", "x\n\nRun Jarvis #10.", cwd=repo)
    run("git", "push", "-q", "origin", "agent/10", cwd=repo)
    run("git", "checkout", "-q", "main", cwd=repo)
    pr = "https://github.com/alex-dev/novainfo/pull/12"
    j = job(repo, tmp_path)
    j.update(kind="repair", run_id=11, branch="agent/11", repair={
        "branch": "agent/10", "pr_url": pr, "parent_run_id": 10, "sub_pr_urls": [],
        "feedback": {"comments": [{"id": 1, "pr": pr, "author": "mario", "at": "t", "file": "app.txt:1",
                                   "text": "usa v3"}],
                     "ci": [{"pr": pr, "name": "build", "conclusion": "failure", "summary": "lint"}]}})
    prompts = []

    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        prompts.append(cmd[2])
        (Path(cwd) / "app.txt").write_text("v3\n")
        return 0, json.dumps({"result": "Messo v3.", "is_error": False})

    calls, api = [], Api()
    runner.execute(j, api, run_agent=agent, gh=fake_gh(calls))
    assert api.updates[-1]["status"] == "done" and api.updates[-1]["tests"] == "passed"
    assert len(prompts) == 1  # test verdi, ma i commenti fanno partire la correzione
    assert '"commenti_pr"' in prompts[0] and '"testo": "usa v3"' in prompts[0] and '"check": "build"' in prompts[0]
    assert "Passati all'agente: 1 commenti di review, check falliti: `build`." in calls[0][-1]
    assert subprocess.run(["git", "show", "agent/10:app.txt"], cwd=remote, capture_output=True,
                          text=True).stdout == "v3\n"


# --- fase "piano" e log dal vivo ---

def test_sh_stream_calls_on_line_and_keeps_semantics(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "CHECK_SECONDS", 0.2)
    seen = []
    code, out = runner.sh_stream("echo uno; echo due; echo errore >&2", tmp_path, 10, on_line=seen.append)
    assert code == 0 and seen == ["uno", "due"] and "uno\ndue\n" in out and "errore" in out
    import time
    start = time.monotonic()
    assert runner.sh_stream("sleep 30 & wait", tmp_path, 60, check=lambda: True)[0] == 130
    assert time.monotonic() - start < 10
    code, out = runner.sh_stream("sleep 5", tmp_path, 1)
    assert code == 124 and "timeout" in out
    assert runner.sh_stream("exit 3", tmp_path, 10)[0] == 3
    assert runner.sh_stream("echo x", tmp_path, 10, on_line=lambda line: 1 / 0)[1].strip() == "x"  # callback che rompe


def test_event_lines_show_actions_not_file_contents():
    root = "/Users/me/.jarvis/worktrees/my-app-7"
    claude = [
        {"type": "system", "subtype": "init"},
        {"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "segreto"},
            {"type": "tool_use", "name": "Read", "input": {"file_path": f"{root}/app/src/A.kt"}},
            {"type": "tool_use", "name": "Edit", "input": {"file_path": f"{root}/B.kt", "old_string": "CONTENUTO"}},
            {"type": "tool_use", "name": "Bash", "input": {"command": "./gradlew test " + "x" * 300}},
            {"type": "tool_use", "name": "TodoWrite", "input": {"todos": []}},
            {"type": "text", "text": "Ho trovato la causa.\nSeconda riga"}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "CONTENUTO DEL FILE"}]}},
    ]
    lines = [line for event in claude for line in claude_event_lines(event, root)]
    assert lines[0] == "📖 Read app/src/A.kt" and lines[1] == "✏️ Edit B.kt"
    assert lines[2].startswith("$ ./gradlew test") and len(lines[2]) <= 150
    assert lines[3] == "💬 Ho trovato la causa. Seconda riga" and len(lines) == 4
    assert not any("CONTENUTO" in line or "segreto" in line for line in lines)

    agy = [
        {"event": "init", "conversation_id": "c"},
        {"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE", "tool_name": "view_file",
                                                 "tool_info": {"name": "view_file", "parameters": {
                                                     "AbsolutePath": f"{root}/C.kt"}}}},
        {"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "view_file"}},
        {"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE", "tool_name": "run_command",
                                                 "tool_info": json.dumps({"name": "run_command", "parameters": {
                                                     "CommandLine": "git status"}})}},
        {"event": "step_update", "step_update": {"step_type": "agent_response", "state": "DONE", "text_delta": "ok\n"}},
    ]
    assert [line for event in agy for line in agy_event_lines(event, root)] == [
        "📖 Read C.kt", "$ git status", "💬 ok"]


def test_log_feed_batches_masks_and_takes_the_rest():
    api = Api()
    feed = runner.LogFeed(api, 7, Path("/w"), flush_seconds=0)
    feed.line("$ curl -H 'Authorization: Bearer abc123def' x")  # gitleaks:allow (token finto: il test verifica che il log lo mascheri)
    feed.line("token=ghp_" + "a" * 30)
    assert api.logs[0] == "$ curl -H 'Authorization: *** x"  # il segreto è coperto, il resto della riga resta
    assert all("abc123" not in line and "ghp_" not in line for line in api.logs)
    slow = runner.LogFeed(api, 7, flush_seconds=999)
    slow.line("a")
    slow.line("b")
    assert slow.take() == ["a", "b"] and slow.take() == []
    on_line = slow.events("claude")
    on_line("non json")
    on_line(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "ciao"}]}}))
    assert slow.take() == ["💬 ciao"]


def test_parse_agent_stream_json_results():
    claude = "\n".join([
        json.dumps({"type": "system", "subtype": "init"}),
        json.dumps({"type": "result", "subtype": "success", "result": "Fatto.", "is_error": False}),
        json.dumps({"type": "rate_limit_event"}),  # dopo il risultato: non deve prevalere
    ])
    assert runner.parse_agent("claude", 0, claude) == ("Fatto.", None, False)
    agy = "\n".join([
        json.dumps({"event": "init"}),
        json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Piano ok", "conversation_id": "c"}}),
    ])
    assert runner.parse_agent("agy", 0, agy) == ("Piano ok", None, False)
    cmd = runner.agent_command(job(Path("/r"), Path("/t")), "p")
    assert cmd[cmd.index("--output-format") + 1] == "stream-json" and "--verbose" in cmd


PLAN_JOB = {"kind": "plan", "plan": {"timeout_minutes": 15}}


def plan_stream(text):
    return "\n".join([json.dumps({"type": "system"}),
                      json.dumps({"type": "result", "subtype": "success", "result": text, "is_error": False})])


def test_plan_run_is_read_only_and_returns_the_plan(repo, tmp_path):
    repo, remote = repo
    j = {**job(repo, tmp_path), **PLAN_JOB, "run_id": 21, "branch": "agent/21"}
    commands = []

    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        commands.append(cmd)
        assert cmd[cmd.index("--tools") + 1] == "Read,Grep,Glob" and "--permission-mode" not in cmd
        assert "NON implementare" in cmd[2] and "crasha" in cmd[2] and "Fix crash" in cmd[2]
        on_line(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Read", "input": {"file_path": "app.txt"}}]}}))
        (Path(cwd) / "app.txt").write_text("rovinato\n")  # un agente che sgarra
        return 0, plan_stream("1. Causa\n2. Modifiche: app.txt")

    api = Api()
    runner.execute_plan(j, api, run_agent=agent)
    final = api.updates[-1]
    assert final["status"] == "done" and final["plan"].startswith("1. Causa") and "annullato" in final["plan"]
    assert final["log"] == ["📝 claude-sonnet prepara il piano (sola lettura)", "📖 Read app.txt"]
    assert "tests" not in final and "pr_url" not in final
    assert not (tmp_path / "wt" / "novainfo-21").exists()  # worktree rimosso
    branches = subprocess.run(["git", "branch", "--list", "agent/*"], cwd=repo, capture_output=True, text=True).stdout
    assert branches.strip() == ""
    assert subprocess.run(["git", "ls-remote", "--heads", "origin"], cwd=repo, capture_output=True,
                          text=True).stdout.count("agent/") == 0  # niente push
    assert (repo / "app.txt").read_text() == "v1\n"


def test_plan_revision_prompt_and_agy_flags(repo, tmp_path):
    repo, _ = repo
    j = {**job(repo, tmp_path), "kind": "plan", "run_id": 22, "branch": "agent/22",
         "executor": {"name": "antigravity", "cli": "agy", "model": "gemini-3.8-flash-high", "family": "google",
                      "skip_permissions": True},
         "plan": {"timeout_minutes": 7, "previous": "VECCHIO PIANO", "note": "aggiungi il changelog"}}

    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        assert cmd[0] == "agy" and cmd[cmd.index("--mode") + 1] == "plan" and "--sandbox" in cmd
        assert "--dangerously-skip-permissions" not in cmd and cmd[cmd.index("--print-timeout") + 1] == "7m"
        assert "VECCHIO PIANO" in cmd[2] and "aggiungi il changelog" in cmd[2]
        return 0, json.dumps({"event": "result", "result": {"response": "Piano nuovo", "status": "SUCCESS"}})

    api = Api()
    runner.execute_plan(j, api, run_agent=agent, usage=usage())
    assert api.updates[-1]["plan"] == "Piano nuovo"
    api2 = Api()
    runner.execute_plan(j, api2, run_agent=lambda *a, **k: pytest.fail("agy non deve partire"), usage=usage(gemini=0))
    assert api2.updates[-1]["status"] == "failed" and api2.updates[-1]["rate_limited"] is True


def test_plan_failures_and_stop(repo, tmp_path):
    repo, _ = repo
    j = {**job(repo, tmp_path), **PLAN_JOB, "run_id": 23, "branch": "agent/23"}
    api = Api()
    runner.execute_plan(j, api, run_agent=lambda *a, **k: (0, plan_stream("  ")))
    assert api.updates[-1]["status"] == "failed" and "nessun piano" in api.updates[-1]["error"]
    j["run_id"] = 24  # il fallimento lascia il worktree su disco: un altro run, un altro worktree
    api = Api(cancel_after=1)  # il controllo dopo il setup passa, quello durante l'agente ferma
    runner.execute_plan(j, api, run_agent=lambda cmd, cwd, t, env, check=None, on_line=None, idle_timeout=None:
                        (130, "[fermato da Telegram]") if check and check() else (0, plan_stream("x")))
    assert api.updates[-1]["status"] == "cancelled"
    assert not (tmp_path / "wt" / "novainfo-24").exists()


def test_approved_plan_goes_into_the_agent_prompt_and_logs_reach_jarvis(repo, tmp_path):
    repo, _ = repo
    j = job(repo, tmp_path)
    j["owner"] = "Alex"
    j["approved_plan"] = "1. Tocca app.txt\n2. Niente altro"

    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        assert "Alex ha approvato questo piano" in cmd[2] and "1. Tocca app.txt" in cmd[2]
        on_line(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Edit", "input": {"file_path": str(Path(cwd) / "app.txt")}}]}}))
        (Path(cwd) / "app.txt").write_text("v2\n")
        return 0, json.dumps({"result": "Fatto.", "is_error": False})

    api, calls = Api(), []
    runner.execute(j, api, run_agent=agent, gh=fake_gh(calls))
    assert api.updates[-1]["status"] == "pr_open"
    sent = [*getattr(api, "logs", []), *api.updates[-1]["log"]]
    assert "🚀 claude-sonnet al lavoro" in sent and "✏️ Edit app.txt" in sent and "🧪 build e test" in sent
    assert "⬆️ commit e push" in sent and "📬 apro le PR" in sent


def test_done_status_is_a_final_update_and_survives_a_dead_tunnel(tmp_path, monkeypatch):
    """Il piano (e la riparazione) finiscono con status "done": se il tunnel è giù l'esito non va perso."""
    pending = tmp_path / "pending.jsonl"
    api = runner.Api("http://127.0.0.1:1", "t", pending=pending, retry_seconds=0)
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    api.update(5, status="done", plan="1. Piano", log=["x"])
    assert json.loads(pending.read_text())["plan"] == "1. Piano"
    api.update(5, step="agent")  # un aggiornamento di avanzamento non va in coda
    assert len(pending.read_text().splitlines()) == 1


def test_owner_name_falls_back_when_the_server_does_not_send_it(repo, tmp_path):
    repo, _ = repo
    j = job(repo, tmp_path)
    j["approved_plan"] = "1. Tocca app.txt"
    prompt = runner.build_prompt(j)
    assert "Owner ha approvato questo piano" in prompt and "{owner}" not in prompt
    j["owner"] = "Ada"
    assert "Ada ha approvato questo piano" in runner.build_prompt(j)


def test_build_prompt_and_plan_prompt_include_user_note(repo, tmp_path):
    repo, _ = repo
    j = job(repo, tmp_path)
    j["user_note"] = "escludi i rimborsi con importo negativo"
    prompt = runner.build_prompt(j)
    assert "- Istruzioni dell'owner: escludi i rimborsi con importo negativo" in prompt
    j["plan"] = {"timeout_minutes": 15}
    plan_prompt = runner.plan_prompt(j)
    assert "- Istruzioni dell'owner: escludi i rimborsi con importo negativo" in plan_prompt


def test_agy_may_read_the_submodules_of_the_project_only():
    agy = providers.get("agy")
    assert "git -C lib grep" in agy.allowed_commands([], ["lib"]) and "git -C lib ls-files" in agy.allowed_commands([], ["lib"])
    assert not [c for c in agy.allowed_commands([], []) if c.startswith("git -C")]


# --- connettività (un host / host separati) ---

def _env(tmp_path, monkeypatch, text="JARVIS_RUNNER_TOKEN=t\n"):
    for k in [k for k in runner.os.environ if k.startswith("JARVIS_")]:
        monkeypatch.delenv(k)
    f = tmp_path / "runner.env"
    f.write_text(text)
    return runner.load_env(f)


def test_load_env_one_host_has_no_tunnel(tmp_path, monkeypatch):
    env = _env(tmp_path, monkeypatch)
    assert env["JARVIS_SSH_HOST"] == ""
    assert env["JARVIS_URL"] == "http://127.0.0.1:8090"


def test_load_env_server_url(tmp_path, monkeypatch):
    env = _env(tmp_path, monkeypatch, "JARVIS_RUNNER_TOKEN=t\nJARVIS_URL=http://jarvis:9000\n")
    assert env["JARVIS_URL"] == "http://jarvis:9000" and env["JARVIS_SSH_HOST"] == ""


def test_load_env_existing_mac_setup(tmp_path, monkeypatch):
    env = _env(tmp_path, monkeypatch, "JARVIS_RUNNER_TOKEN=t\nJARVIS_SSH_HOST=myserver\n")
    assert (env["JARVIS_SSH_HOST"], env["JARVIS_URL"]) == ("myserver", "http://127.0.0.1:8090")
    assert (env["JARVIS_SSH_LOCAL_PORT"], env["JARVIS_SSH_REMOTE_PORT"]) == (8090, 8090)


def test_load_env_split_ports(tmp_path, monkeypatch):
    env = _env(tmp_path, monkeypatch,
               "JARVIS_RUNNER_TOKEN=t\nJARVIS_SSH_HOST=box\nJARVIS_SSH_LOCAL_PORT=9100\nJARVIS_SSH_REMOTE_PORT=8000\n")
    assert env["JARVIS_URL"] == "http://127.0.0.1:9100"
    assert (env["JARVIS_SSH_LOCAL_PORT"], env["JARVIS_SSH_REMOTE_PORT"]) == (9100, 8000)


def test_load_env_bad_port(tmp_path, monkeypatch):
    with pytest.raises(SystemExit):
        _env(tmp_path, monkeypatch, "JARVIS_RUNNER_TOKEN=t\nJARVIS_SSH_LOCAL_PORT=abc\n")


class _Api:
    def __init__(self, ok):
        self.ok = ok

    def healthy(self):
        return self.ok


def test_tunnel_without_host_never_spawns_ssh(monkeypatch):
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: pytest.fail("ssh spawned"))
    assert runner.Tunnel("", _Api(True)).ensure() is True
    assert runner.Tunnel("", _Api(False)).ensure() is False


def test_tunnel_ssh_command_uses_ports(monkeypatch):
    seen = {}

    class P:
        def poll(self):
            return None

    api = _Api(False)

    def popen(cmd, **kw):
        seen["cmd"] = cmd
        api.ok = True
        return P()

    monkeypatch.setattr(runner.subprocess, "Popen", popen)
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    assert runner.Tunnel("myserver", api, 9100, 8000).ensure() is True
    assert seen["cmd"][-3:] == ["-L", "9100:127.0.0.1:8000", "myserver"]


def test_login_shell_is_zsh_on_mac_and_passwd_shell_elsewhere(monkeypatch):
    runner.login_shell.cache_clear()
    try:
        monkeypatch.setattr(runner.sys, "platform", "darwin")
        assert runner.login_shell() == "/bin/zsh"
        runner.login_shell.cache_clear()
        monkeypatch.setattr(runner.sys, "platform", "linux")
        monkeypatch.setattr(runner.os, "access", lambda p, m: p == "/bin/bash")
        monkeypatch.setattr(runner.pwd, "getpwuid", lambda uid: type("P", (), {"pw_shell": "/bin/bash"})())
        assert runner.login_shell() == "/bin/bash"
        runner.login_shell.cache_clear()
        monkeypatch.setattr(runner.pwd, "getpwuid", lambda uid: type("P", (), {"pw_shell": "/nope"})())
        assert runner.login_shell() == "/bin/bash"
    finally:
        monkeypatch.undo()
        runner.login_shell.cache_clear()


def test_cli_not_installed_fails_before_starting_and_asks_for_the_fallback(repo, tmp_path, monkeypatch):
    repo, _ = repo
    monkeypatch.setattr("shutil.which", lambda name: None)
    j = job(repo, tmp_path)  # esecutore claude
    api = Api()
    runner.execute(j, api, run_agent=lambda *a, **k: pytest.fail("l'agente non deve partire"), gh=fake_gh([]))
    final = api.updates[-1]
    assert (final["status"], final["rate_limited"]) == ("failed", True) and "claude non pronto" in final["error"]
    assert {"cli": "claude", "kind": "rate_limited", "reset_at": None} in final["quota"]


# --- run in parallelo ---

class _PoolApi:
    """Api finta: dà i job in coda finché ce ne sono e registra l'elenco dei run attivi a ogni claim."""

    def __init__(self, jobs, max_parallel=2, pending_ok=True):
        self.jobs, self.max_parallel, self.pending_ok = list(jobs), 1, pending_ok
        self.server_max = max_parallel
        self.claims = []

    def flush_pending(self):
        return self.pending_ok

    def claim(self, active):
        self.claims.append(sorted(active))
        self.max_parallel = self.server_max
        return self.jobs.pop(0) if self.jobs else None


def test_pool_runs_up_to_max_parallel_jobs_together():
    import threading
    release, started = threading.Event(), []

    def work(job, api):
        started.append(job["run_id"])
        release.wait(5)

    api = _PoolApi([{"run_id": 1}, {"run_id": 2}, {"run_id": 3}])
    pool = runner.Pool(api, run=work)
    assert pool.claim()["run_id"] == 1  # prima risposta: il server dice max_parallel 2
    assert pool.claim()["run_id"] == 2
    assert pool.free() is False and pool.claim() is None  # niente terzo claim: posti finiti
    assert api.claims == [[], [1]]
    release.set()
    assert pool.join(5) == []
    assert pool.free() is True and pool.wake.is_set()
    assert pool.claim()["run_id"] == 3 and api.claims[-1] == []
    pool.join(5)


def test_pool_stays_at_one_run_with_an_old_server():
    import threading
    release = threading.Event()
    api = _PoolApi([{"run_id": 1}, {"run_id": 2}], max_parallel=1)  # il server vecchio non manda max_parallel
    pool = runner.Pool(api, run=lambda job, a: release.wait(5))
    pool.claim()
    assert pool.free() is False and pool.claim() is None
    release.set()
    pool.join(5)


def test_pool_does_not_claim_with_outcomes_still_pending():
    api = _PoolApi([{"run_id": 1}], pending_ok=False)
    assert runner.Pool(api, run=lambda job, a: None).claim() is None and api.claims == []


def test_pool_releases_the_slot_only_after_the_final_update():
    """Il run esce dagli attivi solo a esito consegnato (o in PENDING): se no il server lo vedrebbe orfano."""
    seen = []
    api = _PoolApi([{"run_id": 7}])
    pool = runner.Pool(api, run=lambda job, a: seen.append(dict(pool.active)))
    pool.claim()
    pool.join(5)
    assert 7 in seen[0] and pool.active == {}


def test_api_claim_reads_max_parallel_and_sends_active(monkeypatch):
    api = runner.Api("http://x", "t")
    bodies = []

    def fake(path, body):
        bodies.append(body)
        return {"run": None, "max_parallel": 2} if len(bodies) == 1 else {"run": None}

    monkeypatch.setattr(api, "_post", fake)
    api.claim([3, 1])
    assert bodies[0] == {"active": [1, 3]} and api.max_parallel == 2
    api.claim([])
    assert api.max_parallel == 1  # risposta senza max_parallel (server vecchio): un run alla volta


def test_shutdown_during_agent_fails_the_run_and_keeps_the_worktree(repo, tmp_path, monkeypatch):
    """Arresto del runner (SIGTERM), non "ferma N": il run risulta fallito e si può riprendere, worktree compreso."""
    repo, _ = repo
    monkeypatch.setattr(runner, "SHUTDOWN", __import__("threading").Event())
    api = Api()

    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        runner.SHUTDOWN.set()
        return (130, "") if check and check() else (0, "{}")

    runner.execute(job(repo, tmp_path), api, run_agent=agent, gh=fake_gh([]))
    last = api.updates[-1]
    assert (last["status"], last["step"]) == ("failed", "agent")
    from jarvis import i18n
    assert last["error"] in {i18n.messages(c)["runner.err.shutdown"] for c in ("it", "en")}
    assert (tmp_path / "wt" / "novainfo-7").exists()


def test_shutdown_stops_running_jobs(monkeypatch, tmp_path):
    """SIGTERM: i run in corso vedono lo stop al prossimo controllo, come con "ferma N"."""
    monkeypatch.setattr(runner, "SHUTDOWN", __import__("threading").Event())
    monkeypatch.setattr(runner, "CHECK_SECONDS", 1)
    runner.SHUTDOWN.set()
    code, _ = runner.sh("sleep 30", tmp_path, 60, check=lambda: runner.SHUTDOWN.is_set())
    assert code == 130


def test_repo_lock_is_shared_by_worktrees_of_the_same_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    run("git", "init", "-q", "-b", "main", cwd=repo)
    run("git", "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "i", cwd=repo)
    run("git", "worktree", "add", "-q", str(tmp_path / "wt"), cwd=repo)
    assert runner.repo_lock(repo) is runner.repo_lock(tmp_path / "wt")
    other = tmp_path / "other"
    other.mkdir()
    run("git", "init", "-q", cwd=other)
    assert runner.repo_lock(other) is not runner.repo_lock(repo)


def test_agent_env_disables_git_auto_gc(tmp_path):
    env = runner.agent_env(tmp_path / "hooks")
    keys = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))}
    assert keys["gc.auto"] == "0" and keys["credential.helper"] == ""
    assert (tmp_path / "hooks" / "pre-push").stat().st_mode & 0o111


def test_rebase_stacked_drops_the_merged_commits_of_the_pr_below(repo, tmp_path):
    """PR impilata su una PR mergiata con squash (branch sotto già cancellato): restano solo i commit propri."""
    repo, _ = repo
    run("git", "checkout", "-q", "-b", "agent/5", cwd=repo)
    (repo / "s.txt").write_text("s\n")
    run("git", "add", "s.txt", cwd=repo)
    run("git", "commit", "-qm", "S", cwd=repo)
    run("git", "push", "-q", "origin", "agent/5", "agent/5:refs/pull/12/head", cwd=repo)
    run("git", "checkout", "-q", "-b", "agent/6", cwd=repo)
    (repo / "r.txt").write_text("r\n")
    run("git", "add", "r.txt", cwd=repo)
    run("git", "commit", "-qm", "R", cwd=repo)
    run("git", "push", "-q", "origin", "agent/6", cwd=repo)
    run("git", "checkout", "-q", "main", cwd=repo)
    (repo / "s.txt").write_text("s\n")  # squash merge: stesso contenuto, commit diverso
    run("git", "add", "s.txt", cwd=repo)
    run("git", "commit", "-qm", "S (squash)", cwd=repo)
    run("git", "push", "-q", "origin", "main", ":agent/5", cwd=repo)
    run("git", "fetch", "-q", "--prune", cwd=repo)
    wt = tmp_path / "wt6"
    run("git", "worktree", "add", "-q", "--detach", str(wt), "origin/agent/6", cwd=repo)

    start = runner.rebase_stacked(repo, wt, "origin/main", 6,
                                  {"pr_number": 12, "pr_url": "https://github.com/x/y/pull/12", "branch": "agent/5"},
                                  "worktree")
    log = subprocess.run(["git", "log", "--format=%s", "origin/main..HEAD"], cwd=wt, capture_output=True,
                         text=True).stdout.split()
    assert start and log == ["R"] and (wt / "s.txt").exists() and (wt / "r.txt").exists()
    refs = subprocess.run(["git", "for-each-ref", "refs/jarvis"], cwd=repo, capture_output=True, text=True).stdout
    assert refs == ""  # il ref temporaneo non resta
    assert runner.rebase_stacked(repo, wt, "origin/main", 6, None, "worktree") is None


def test_stacked_pr_body_points_to_the_pr_below(tmp_path):
    j = job(Path("."), tmp_path) | {"repo": "alex-dev/novainfo",
                                    "stacked_on": {"run_id": 5, "pr_url": "https://github.com/x/y/pull/12",
                                                   "branch": "agent/5"}}
    body = runner.pr_body(j, "fatto", "passed", "", [], repo="alex-dev/novainfo")
    assert "#5" in body and "https://github.com/x/y/pull/12" in body
    assert "pull/12" not in runner.pr_body(j, "fatto", "passed", "", [], repo="alex-dev/my-lib")


def test_api_claim_sends_runner_id(monkeypatch):
    sent = []
    api = runner.Api("http://127.0.0.1:9", "t", runner_id="vps")
    monkeypatch.setattr(api, "_post", lambda path, body: sent.append((path, body)) or {"run": None})
    api.claim([3])
    assert sent == [("/runner/claim", {"active": [3], "runner_id": "vps"})]


def test_runner_id_from_env():
    assert runner.runner_id_from_env({}) is None
    assert runner.runner_id_from_env({"JARVIS_RUNNER_ID": ""}) is None
    assert runner.runner_id_from_env({"JARVIS_RUNNER_ID": "vps"}) == "vps"
    with pytest.raises(SystemExit, match="JARVIS_RUNNER_ID"):
        runner.runner_id_from_env({"JARVIS_RUNNER_ID": "cloud"})


def test_agent_env_never_carries_runner_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_RUNNER_TOKEN", "secret-token")
    monkeypatch.setenv("JARVIS_URL", "http://jarvis:8080")
    monkeypatch.setenv("JARVIS_RUNNER_ID", "vps")
    env = runner.agent_env(tmp_path / "hooks")
    assert not [k for k in env if k.startswith("JARVIS_")]  # niente token, URL del server, id
    env = runner.agent_env(tmp_path / "hooks", {"url": "http://127.0.0.1:1", "token": "m", "run_id": 3})
    assert {k for k in env if k.startswith("JARVIS_")} == {"JARVIS_MSG_URL", "JARVIS_MSG_TOKEN", "JARVIS_RUN_ID"}
    assert "secret-token" not in env.values()


def test_project_command_env_never_carries_runner_credentials(monkeypatch):
    base = {"PATH": "/bin", "JARVIS_RUNNER_TOKEN": "t", "JARVIS_URL": "u", "CLAUDE_CODE_OAUTH_TOKEN": "o",
            "GH_TOKEN": "g", "GITHUB_TOKEN": "g2", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "k",
            "GIT_CONFIG_VALUE_0": "v", "NPM_CONFIG_CACHE": "/c"}
    for k, v in base.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("JARVIS_RUNNER_ID", raising=False)
    mac = runner.project_env()  # Mac: i build possono usare GH_TOKEN (pacchetti privati), mai le credenziali del runner
    assert "JARVIS_RUNNER_TOKEN" not in mac and "CLAUDE_CODE_OAUTH_TOKEN" not in mac and mac["GH_TOKEN"] == "g"
    monkeypatch.setenv("JARVIS_RUNNER_ID", "vps")
    vps = runner.project_env()
    assert not [k for k in vps if k.startswith(("JARVIS_", "GIT_CONFIG"))]
    assert not {"GH_TOKEN", "GITHUB_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"} & vps.keys()
    assert vps["PATH"] == "/bin" and vps["NPM_CONFIG_CACHE"] == "/c"  # il resto dell'ambiente resta


def test_permission_denials_extracted_from_recorded_stream_and_passed_to_next_prompt(repo, tmp_path):
    repo, _ = repo
    fixture = Path(__file__).parent / "fixtures" / "providers" / "claude" / "stream_denied.jsonl"
    stream_out = fixture.read_text()

    # 1. Run 1: agente riceve denial dal stream registrato e fallisce senza modifiche -> permission_denials inviati
    api1 = Api()
    runner.execute(job(repo, tmp_path), api1,
                   run_agent=lambda *a, **k: (0, stream_out), gh=fake_gh([]))
    final1 = api1.updates[-1]
    assert final1["status"] == "failed"
    assert final1["permission_denials"] == ["Bash: git push origin main", "WebFetch: https://example.com/spec"]

    # 2. Run 1b: fallback (rate_limited=True) con denial -> permission_denials inviati anche sul percorso quota
    rate_out = stream_out.replace('"is_error":false', '"is_error":true').replace(
        '"Blocked by denied commands."', '"Claude usage limit reached"')
    api_rl = Api()
    runner.execute({**job(repo, tmp_path), "run_id": 8, "branch": "agent/8"}, api_rl,
                   run_agent=lambda *a, **k: (0, rate_out), gh=fake_gh([]))
    final_rl = api_rl.updates[-1]
    assert (final_rl["status"], final_rl["rate_limited"]) == ("failed", True)
    assert final_rl["permission_denials"] == ["Bash: git push origin main", "WebFetch: https://example.com/spec"]

    # 3. Run 2: job successivo riceve denied_tools -> build_prompt include la nota localizzata (it + en)
    next_job = {**job(repo, tmp_path), "run_id": 9, "branch": "agent/9",
                "denied_tools": final1["permission_denials"]}
    prompt_it = runner.build_prompt(next_job)
    assert "rifiutati l'ultima volta" in prompt_it
    assert "`Bash: git push origin main`" in prompt_it and "`WebFetch: https://example.com/spec`" in prompt_it
    assert "non riprovarli" in prompt_it

    prompt_en = runner.build_prompt({**next_job, "locale": "en"})
    assert "refused last time" in prompt_en
    assert "`Bash: git push origin main`" in prompt_en and "do not retry them" in prompt_en


def test_permission_denials_propagate_to_fix_round_and_not_from_plan_or_review(repo, tmp_path):
    repo, _ = repo
    j = job(repo, tmp_path, test='test "$(cat app.txt)" = v3')
    j.update(reviewer={"name": "claude-sonnet", "cli": "claude", "model": "sonnet", "family": "anthropic"})
    prompts = []

    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        if "--tools" in cmd:  # revisore in sola lettura: eventuali denial qui non vengono salvati
            return 0, json.dumps({
                "type": "result",
                "structured_output": {"verdict": "ok", "summary": "Ok", "issues": []},
                "permission_denials": [{"tool_name": "Edit", "tool_input": {"file_path": "app.txt"}}],
            })
        prompts.append(cmd[2])
        fixing = "<review>" in cmd[2]
        (Path(cwd) / "app.txt").write_text("v3\n" if fixing else "v2\n")
        if not fixing:
            return 0, json.dumps({
                "type": "result", "result": "Fatto v2.", "is_error": False,
                "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "rm -rf /tmp/x"}}],
            })
        return 0, json.dumps({"type": "result", "result": "Fatto v3.", "is_error": False})

    api, calls = Api(), []
    runner.execute(j, api, run_agent=agent, gh=fake_gh(calls))
    assert len(prompts) == 2
    assert "Bash: rm -rf /tmp/x" not in prompts[0]
    assert "`Bash: rm -rf /tmp/x`" in prompts[1] and "non riprovarli" in prompts[1]
    assert api.updates[-1]["permission_denials"] == ["Bash: rm -rf /tmp/x"]

    # Piano (sola lettura): non raccoglie né invia permission_denials
    plan_job = {**job(repo, tmp_path), "kind": "plan", "run_id": 25, "branch": "agent/25",
                "plan": {"timeout_minutes": 15}}
    plan_api = Api()
    runner.execute_plan(plan_job, plan_api, run_agent=lambda *a, **k: (0, json.dumps({
        "type": "result", "subtype": "success", "result": "Piano", "is_error": False,
        "permission_denials": [{"tool_name": "Edit", "tool_input": {"file_path": "app.txt"}}],
    })))
    assert plan_api.updates[-1]["status"] == "done"
    assert "permission_denials" not in plan_api.updates[-1]


class _FakePreflightProvider(providers.Provider):
    name = "fakecli"
    binary = "fakecli"
    capabilities = frozenset({"execute"})

    def __init__(self, fail_models=(), ready_error=None):
        self.fail_models = set(fail_models)
        self.ready_error = ready_error

    def check_ready(self):
        return self.ready_error

    def build_exec_cmd(self, executor, prompt, *, commands, skip_permissions, timeout_minutes):
        return ["fakecli", "-p", prompt, "--model", executor["model"]]

    def build_plan_cmd(self, executor, prompt, *, timeout_minutes):
        return ["fakecli", "-p", prompt]

    def build_review_cmd(self, reviewer, prompt, *, schema, timeout_minutes):
        return ["fakecli", "-p", prompt]

    def build_structured_cmd(self, model, system, message, schema):
        return ["fakecli", "-p", message, "--model", model]

    def parse_structured(self, returncode, stdout, stderr):
        return {}

    def parse_output(self, code, output):
        return output, None, False

    def parse_review(self, code, output):
        return {}, None, False

    def allowed_commands(self, commands, submodule_paths):
        return []

    def build_probe_cmd(self, model, prompt="ping"):
        return ["fakecli", "--probe", prompt, "--model", model]

    def parse_probe(self, code, stdout, stderr):
        return None if code == 0 else (stderr or stdout).strip()


def test_preflight_probes_empty_dir_and_caches_by_cli_version_model(tmp_path, monkeypatch):
    fake = _FakePreflightProvider()
    monkeypatch.setitem(providers.REGISTRY, "fakecli", fake)
    version = ["1.0.0"]
    probes = []
    sent = []

    class FakeApi:
        def preflight(self, results):
            sent.append(results)

    def fake_run(cmd, cwd, timeout, env=None):
        assert list(Path(cwd).iterdir()) == []  # cartella temporanea vuota
        assert not [k for k in (env or {}) if k.startswith("JARVIS_")]
        if "--version" in cmd:
            return 0, f"fakecli {version[0]}\n", ""
        model = cmd[cmd.index("--model") + 1]
        probes.append((version[0], model, cmd[cmd.index("--probe") + 1]))
        return 0, "pong", ""

    execs = [
        {"name": "fake-a", "cli": "fakecli", "model": "m1"},
        {"name": "fake-a-dup", "cli": "fakecli", "model": "m1"},
        {"name": "fake-b", "cli": "fakecli", "model": "m2"},
    ]
    res1 = runner.preflight_executors(execs, api=FakeApi(), cache_path=tmp_path / "cache.json", run=fake_run)
    assert res1 == [{"executor": "fake-a", "ok": True}, {"executor": "fake-a-dup", "ok": True},
                    {"executor": "fake-b", "ok": True}]
    assert probes == [("1.0.0", "m1", "ping"), ("1.0.0", "m2", "ping")]
    assert len(sent) == 1

    # Cache hit: stessa versione CLI -> nessuna sonda
    probes.clear()
    res2 = runner.preflight_executors(execs, api=FakeApi(), cache_path=tmp_path / "cache.json", run=fake_run)
    assert res2 == res1 and probes == []

    # Cambio versione CLI -> nuova sonda per ogni (cli, version, model)
    version[0] = "1.1.0"
    res3 = runner.preflight_executors(execs, api=FakeApi(), cache_path=tmp_path / "cache.json", run=fake_run)
    assert res3 == res1 and probes == [("1.1.0", "m1", "ping"), ("1.1.0", "m2", "ping")]


def test_preflight_failing_probe_is_not_cached_and_recovers(tmp_path, monkeypatch):
    fake = _FakePreflightProvider()
    monkeypatch.setitem(providers.REGISTRY, "fakecli", fake)
    failing = {"bad"}
    probes = []
    sent = []

    class FakeApi:
        def preflight(self, results):
            sent.append(results)

    def fake_run(cmd, cwd, timeout, env=None):
        if "--version" in cmd:
            return 0, "1.0.0\n", ""
        model = cmd[cmd.index("--model") + 1]
        probes.append(model)
        if model in failing:
            return 1, "", "model retired"
        return 0, "pong", ""

    execs = [{"name": "ok-ex", "cli": "fakecli", "model": "good"},
             {"name": "bad-ex", "cli": "fakecli", "model": "bad"}]
    res1 = runner.preflight_executors(execs, api=FakeApi(), cache_path=tmp_path / "cache.json", run=fake_run)
    assert res1 == [{"executor": "ok-ex", "ok": True}, {"executor": "bad-ex", "ok": False, "error": "model retired"}]
    assert probes == ["good", "bad"]

    # Al riavvio successivo: good è in cache (nessuna sonda), bad riprova e se risolto recupera
    probes.clear()
    failing.clear()
    res2 = runner.preflight_executors(execs, api=FakeApi(), cache_path=tmp_path / "cache.json", run=fake_run)
    assert res2 == [{"executor": "ok-ex", "ok": True}, {"executor": "bad-ex", "ok": True}]
    assert probes == ["bad"]


def test_preflight_api_handles_legacy_404(monkeypatch):
    import urllib.error
    api = runner.Api("http://127.0.0.1:9", "t")

    def raise_404(*a, **kw):
        raise urllib.error.HTTPError("http://127.0.0.1:9", 404, "Not Found", {}, None)

    monkeypatch.setattr(api, "_get", raise_404)
    monkeypatch.setattr(api, "_post", raise_404)
    assert api.executors() == []
    assert api.preflight([{"executor": "x", "ok": True}]) is None


def test_preflight_model_resolution_alias_upgrade_and_errors(tmp_path, monkeypatch):
    class FakeModelCliProvider(_FakePreflightProvider):
        def list_models_cmd(self):
            return ["fakecli", "models"]

        def parse_models(self, stdout):
            return [line.split("\t")[0].strip() for line in stdout.splitlines() if "\t" in line]

        def resolve_model(self, configured, available=None):
            if configured.lower() == "default":
                return "", None
            if available is None:
                return configured, None
            if configured in available:
                return configured, None
            matches = [m for m in available if all(t in m.split("-") for t in configured.lower().split("-"))]
            if len(matches) == 1:
                return matches[0], None
            return None, f"ambiguous or missing {configured!r}"

        def build_probe_cmd(self, model, prompt="ping"):
            return ["fakecli", "--probe", prompt, *(["--model", model] if model else [])]

        def build_exec_cmd(self, executor, prompt, *, commands, skip_permissions, timeout_minutes):
            return ["fakecli", "exec", *(["--model", executor["model"]] if executor["model"] else [])]

        def build_plan_cmd(self, executor, prompt, *, timeout_minutes):
            return ["fakecli", "plan", *(["--model", executor["model"]] if executor["model"] else [])]

        def build_review_cmd(self, reviewer, prompt, *, schema, timeout_minutes):
            return ["fakecli", "review", *(["--model", reviewer["model"]] if reviewer["model"] else [])]

    monkeypatch.setitem(providers.REGISTRY, "fakecli", FakeModelCliProvider())
    monkeypatch.setattr(runner, "_RESOLVED_MODELS", {})

    available_out = ["gemini-4-carbon-high\tGemini 4 Carbon (High)"]
    probes = []

    class FakeApi:
        def preflight(self, results):
            pass

    def fake_run(cmd, cwd, timeout, env=None):
        if "--version" in cmd:
            return 0, "1.0.0\n", ""
        if cmd == ["fakecli", "models"]:
            return 0, "\n".join(available_out), ""
        model = cmd[cmd.index("--model") + 1] if "--model" in cmd else "<default>"
        probes.append(model)
        return 0, "pong", ""

    cache_path = tmp_path / "cache.json"
    execs = [
        {"name": "agy-alias", "cli": "fakecli", "model": "carbon-high"},
        {"name": "agy-def", "cli": "fakecli", "model": "default"},
    ]
    res1 = runner.preflight_executors(execs, api=FakeApi(), cache_path=cache_path, run=fake_run)
    assert res1 == [{"executor": "agy-alias", "ok": True}, {"executor": "agy-def", "ok": True}]
    assert probes == ["gemini-4-carbon-high", "<default>"]

    # agent/plan/review commands use the resolved model without altering job dict
    job = {"executor": {"name": "agy-alias", "cli": "fakecli", "model": "carbon-high"},
           "project": {"setup": None, "build": None, "test": None},
           "limits": {"agent_timeout_minutes": 10}, "plan": {"timeout_minutes": 5}}
    assert runner.agent_command(job, "go") == ["fakecli", "exec", "--model", "gemini-4-carbon-high"]
    assert runner.plan_command(job, "plan") == ["fakecli", "plan", "--model", "gemini-4-carbon-high"]
    assert runner.review_command(job["executor"], "rev", 5) == ["fakecli", "review", "--model", "gemini-4-carbon-high"]
    def_job = {**job, "executor": {"name": "agy-def", "cli": "fakecli", "model": "default"}}
    assert runner.agent_command(def_job, "go") == ["fakecli", "exec"]

    # Upgrade server-side with identical CLI version: re-probes new slug and reports change
    probes.clear()
    available_out = ["gemini-5-carbon-high\tGemini 5 Carbon (High)"]
    res2 = runner.preflight_executors(execs, api=FakeApi(), cache_path=cache_path, run=fake_run)
    assert res2 == [
        {"executor": "agy-alias", "ok": True,
         "resolved_model": "gemini-5-carbon-high", "previous_model": "gemini-4-carbon-high"},
        {"executor": "agy-def", "ok": True},
    ]
    assert probes == ["gemini-5-carbon-high"]

    # Retired model fails fast at resolution without wasting a ping probe
    probes.clear()
    res3 = runner.preflight_executors(
        [{"name": "retired", "cli": "fakecli", "model": "gemini-3.8-flash-high"}],
        api=FakeApi(), cache_path=cache_path, run=fake_run,
    )
    assert res3[0]["ok"] is False and "gemini-3.8-flash-high" in res3[0]["error"]
    assert probes == []


def _pid_alive(pid):
    """True se il processo esiste ed e' vivo (uno zombie non raccolto conta come morto)."""
    import os
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def test_sh_stream_idle_watchdog_kills_silent_and_keeps_chatty(tmp_path):
    import os
    import sys
    import time
    pid_file = tmp_path / "child.pid"
    script = (
        f"import pathlib, subprocess, sys, time; "
        f"c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(c.pid)); "
        f"print('inizio', flush=True); time.sleep(30)"
    )
    start = time.monotonic()
    code, out = runner.sh_stream([sys.executable, "-c", script], tmp_path, 15, idle_timeout=0.4)
    elapsed = time.monotonic() - start
    assert code == runner.IDLE_TIMEOUT_CODE and "inizio" in out and elapsed < 5
    child_pid = int(pid_file.read_text())
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and _pid_alive(child_pid):
        time.sleep(0.05)
    assert not _pid_alive(child_pid)

    # Una corsa chiacchierona su stdout o stderr oltre idle_timeout non viene interrotta
    code_out, out_out = runner.sh_stream(
        [sys.executable, "-c", "import time\nfor i in range(1, 6):\n print(f'r{i}', flush=True); time.sleep(0.12)"],
        tmp_path, 10, idle_timeout=0.35,
    )
    assert code_out == 0 and all(f"r{i}" in out_out for i in range(1, 6))

    code_err, out_err = runner.sh_stream(
        [sys.executable, "-c",
         "import sys, time\nfor i in range(1, 6):\n print(f'e{i}', file=sys.stderr, flush=True); time.sleep(0.12)"],
        tmp_path, 10, idle_timeout=0.35,
    )
    assert code_err == 0 and all(f"e{i}" in out_err for i in range(1, 6))


def test_execute_idle_watchdog_kills_hung_agent_and_allows_chatty(repo, tmp_path):
    import sys
    import time
    repo, _ = repo
    j = job(repo, tmp_path)
    j["limits"]["agent_timeout_minutes"] = 1
    j["limits"]["agent_idle_minutes"] = 0.005  # 0.3s: scatta ben prima del timeout di 60s

    hung_script = "import sys, time; print('{\"type\":\"system\"}', flush=True); time.sleep(30)"

    def hung_agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        return runner.sh_stream([sys.executable, "-c", hung_script], cwd, timeout, env, check=check,
                                on_line=on_line, idle_timeout=idle_timeout)

    api = Api()
    start = time.monotonic()
    runner.execute(j, api, run_agent=hung_agent, gh=fake_gh([]))
    elapsed = time.monotonic() - start
    last = api.updates[-1]
    assert elapsed < 5
    assert (last["status"], last["step"], last["rate_limited"]) == ("failed", "agent", False)
    assert last["error"] == "bloccato allo step agent, nessun output da 0.005 min"
    assert (tmp_path / "wt" / "novainfo-7").exists()

    # Un agente chiacchierone che supera agent_idle_minutes complessivi finisce regolarmente
    chatty_script = (
        "import json, pathlib, time; "
        "[print(json.dumps({'type':'system'}), flush=True) or time.sleep(0.12) for _ in range(5)]; "
        "pathlib.Path('app.txt').write_text('v2\\n'); "
        "print(json.dumps({'type':'result','subtype':'success','result':'Fatto.','is_error':False}), flush=True)"
    )

    def chatty_agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        return runner.sh_stream([sys.executable, "-c", chatty_script], cwd, timeout, env, check=check,
                                on_line=on_line, idle_timeout=idle_timeout)

    j_chatty = {**j, "run_id": 8, "branch": "agent/8"}
    api2, calls = Api(), []
    runner.execute(j_chatty, api2, run_agent=chatty_agent, gh=fake_gh(calls))
    assert api2.updates[-1]["status"] == "pr_open"

    # Anche execute_plan usa il watchdog di inattività
    j_plan = {**j, **PLAN_JOB, "run_id": 9, "branch": "agent/9"}
    api3 = Api()
    runner.execute_plan(j_plan, api3, run_agent=hung_agent)
    assert (api3.updates[-1]["status"], api3.updates[-1]["step"]) == ("failed", "agent")
    assert api3.updates[-1]["error"] == "bloccato allo step agent, nessun output da 0.005 min"


def test_idle_watchdog_provider_gating_and_parse_agent(repo, tmp_path):
    repo, _ = repo
    seen_idle = []

    def agent(cmd, cwd, timeout, env, check=None, on_line=None, idle_timeout=None):
        seen_idle.append(idle_timeout)
        (Path(cwd) / "app.txt").write_text("v2\n")
        return 0, json.dumps({"result": "ok", "is_error": False})

    # Provider senza streams_output (copilot): idle_timeout resta None
    j_cp = job(repo, tmp_path)
    j_cp["executor"] = {"name": "copilot", "cli": "copilot", "model": "auto", "family": "github"}
    j_cp["limits"]["agent_idle_minutes"] = 20
    runner.execute(j_cp, Api(), run_agent=agent, gh=fake_gh([]))
    assert seen_idle == [None]

    # Server vecchio (senza agent_idle_minutes in limits): usa il default 20 min
    j_old = {**job(repo, tmp_path), "run_id": 8, "branch": "agent/8"}
    runner.execute(j_old, Api(), run_agent=agent, gh=fake_gh([]))
    assert seen_idle[-1] == 20 * 60

    assert runner._agent_idle_minutes({}, "claude") == 20.0
    assert runner._agent_idle_minutes({"agent_idle_minutes": "bad"}, "claude") == 20.0
    assert runner._agent_idle_minutes({"agent_idle_minutes": 0}, "claude") is None
    assert runner._agent_idle_minutes({"agent_idle_minutes": 10}, "copilot") is None

    # parse_agent gestisce 125 prima del provider (nessun falso rate_limited o successo)
    noisy = json.dumps({"type": "result", "result": "usage limit reached", "is_error": False})
    assert runner.parse_agent("claude", runner.IDLE_TIMEOUT_CODE, noisy, step="fix", idle_minutes=20) == (
        "", "bloccato allo step fix, nessun output da 20 min", False)
