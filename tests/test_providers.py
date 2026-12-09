import json
import subprocess

import pytest

from jarvis import providers
from jarvis.providers.base import Provider, ProviderError, run_structured
from jarvis.providers.agy import AgyProvider
from jarvis.providers.claude import ClaudeProvider

SCHEMA = {"type": "object"}
claude = ClaudeProvider()


def test_registry_maps_cli_names_to_providers():
    assert providers.get("claude") is claude or isinstance(providers.get("claude"), ClaudeProvider)
    assert providers.get("nope") is None
    assert isinstance(providers.get("claude"), Provider)
    assert {"execute", "plan_structured", "review", "streams_output"} <= providers.get("claude").capabilities
    assert "quota" not in providers.get("claude").capabilities  # Claude non espone le quote
    assert isinstance(providers.get("agy"), AgyProvider)
    assert {"quota", "streams_output"} <= providers.get("agy").capabilities
    assert not providers.can("copilot", "streams_output")
    assert providers.can("agy", "plan_structured") and providers.can("claude", "plan_structured")
    assert not providers.can("nope", "execute")


def test_claude_exec_command_allows_project_commands_and_blocks_push():
    cmd = claude.build_exec_cmd({"model": "sonnet"}, "p", skip_permissions=False, timeout_minutes=60,
                                commands=["./gradlew test && yarn lint", None, "uv run pytest"])
    assert cmd[:6] == ["claude", "-p", "p", "--model", "sonnet", "--output-format"]
    assert cmd[cmd.index("--permission-mode") + 1] == "acceptEdits"
    allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
    assert allowed[:2] == ["Agent", "Task"] and {"Bash(./gradlew:*)", "Bash(yarn lint:*)", "Bash(uv run:*)"} <= set(allowed)
    assert cmd[cmd.index("--disallowedTools") + 1] == "Bash(git push:*),Bash(gh:*)"
    assert cmd[cmd.index("--setting-sources") + 1] == "project,local"


def test_claude_plan_and_review_commands_are_read_only():
    plan = claude.build_plan_cmd({"model": "opus"}, "p", timeout_minutes=15)
    assert plan[plan.index("--tools") + 1] == "Read,Grep,Glob" and "--no-session-persistence" in plan
    assert "--permission-mode" not in plan
    review = claude.build_review_cmd({"model": "haiku"}, "p", schema=SCHEMA, timeout_minutes=15)
    assert review[review.index("--json-schema") + 1] == json.dumps(SCHEMA)
    assert review[review.index("--tools") + 1] == "Read,Grep,Glob"
    assert review[review.index("--output-format") + 1] == "json"


def test_claude_structured_command_has_no_tools_or_settings():
    cmd = claude.build_structured_cmd("sonnet", "sys", "msg", SCHEMA)
    assert cmd[:3] == ["claude", "-p", "msg"] and cmd[cmd.index("--system-prompt") + 1] == "sys"
    assert cmd[cmd.index("--tools") + 1] == "" and cmd[cmd.index("--setting-sources") + 1] == ""
    assert {"--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"} <= set(cmd)


def test_claude_parse_structured():
    ok = json.dumps({"structured_output": {"a": 1}})
    assert claude.parse_structured(0, ok, "") == {"a": 1}
    with pytest.raises(ProviderError, match="exit 1: boom"):
        claude.parse_structured(1, "not json", "boom")
    with pytest.raises(ProviderError, match="claude -p error_max_turns"):
        claude.parse_structured(0, json.dumps({"is_error": True, "subtype": "error_max_turns", "result": "x"}), "")


def test_claude_parse_output_and_review():
    assert claude.parse_output(124, "")[1] == "agente oltre il tempo massimo"
    done = json.dumps({"type": "result", "result": "Fatto."})
    assert claude.parse_output(0, done) == ("Fatto.", None, False)
    assert claude.parse_output(1, "Claude AI usage limit reached|1760000000\n")[2] is True
    assert claude.parse_review(124, "")[1] == "revisore oltre il tempo massimo"
    review = {"verdict": "ok", "summary": "s", "issues": []}
    assert claude.parse_review(0, json.dumps({"structured_output": review})) == (review, None, False)
    assert claude.parse_review(0, json.dumps({"result": "x"}))[1] == "il revisore non ha restituito la review strutturata"
    assert claude.quota_reset("limit reached|1760000000") == "2025-10-09T08:53:20+00:00"


def test_check_ready_reports_a_missing_binary(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert claude.check_ready() == "claude non trovato nel PATH"
    monkeypatch.setattr("shutil.which", lambda name: "/bin/claude")
    assert claude.check_ready() is None


def test_run_structured_runs_in_a_temp_dir_and_maps_timeouts(monkeypatch):
    seen = {}

    def fake_run(cmd, cwd, capture_output, text, timeout):
        seen.update(cmd=cmd, cwd=cwd, timeout=timeout)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"structured_output": {"ok": True}}), "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert run_structured(claude, "sys", "msg", SCHEMA, "sonnet", 30) == {"ok": True}
    assert seen["timeout"] == 30 and seen["cmd"][0] == "claude" and "jarvis" not in seen["cwd"]

    def timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 5)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(ProviderError, match="claude -p oltre 5s"):
        run_structured(claude, "s", "m", SCHEMA, "sonnet", 5)


agy = AgyProvider()


def test_agy_commands_follow_the_current_flags():
    ex = agy.build_exec_cmd({"model": "gemini-3.8-flash-high"}, "p", commands=[], skip_permissions=False, timeout_minutes=60)
    assert ex == ["agy", "-p", "p", "--model", "gemini-3.8-flash-high", "--mode", "accept-edits",
                  "--output-format", "stream-json", "--print-timeout", "60m"]
    skip = agy.build_exec_cmd({"model": "m"}, "p", commands=[], skip_permissions=True, timeout_minutes=5)
    assert skip[5] == "--dangerously-skip-permissions" and "--mode" not in skip
    plan = agy.build_plan_cmd({"model": "m"}, "p", timeout_minutes=15)
    assert plan[plan.index("--mode") + 1] == "plan" and "--sandbox" in plan and plan[-1] == "15m"
    review = agy.build_review_cmd({"model": "m"}, "p", schema=SCHEMA, timeout_minutes=15)
    assert "--sandbox" in review and review[review.index("--json-schema") + 1] == json.dumps(SCHEMA)
    assert review[review.index("--output-format") + 1] == "json" and review[-1] == "15m"


def test_agy_allows_read_only_git_in_the_given_submodules():
    allowed = agy.allowed_commands([], ["lib"])
    assert "git status" in allowed and "git -C lib grep" in allowed and "git -C lib ls-files" in allowed
    assert not [c for c in agy.allowed_commands([], []) if c.startswith("git -C")]
    assert "Bash" not in " ".join(claude.allowed_commands(["./gradlew test"], []))
    assert "./gradlew" in claude.allowed_commands(["./gradlew test"], [])


def test_agy_parse_output(tmp_path, monkeypatch):
    assert agy.parse_output(124, "")[1] == "agente oltre il tempo massimo"
    ok = json.dumps({"status": "SUCCESS", "response": "Fatto"})
    assert agy.parse_output(0, ok) == ("Fatto", None, False)
    summary, error, limited = agy.parse_output(3, 'AGY_ERROR: {"code": "RESOURCE_EXHAUSTED"}')
    assert error.startswith("agy: ") and limited is True
    monkeypatch.setattr("jarvis.providers.agy.AGY_CONVERSATIONS", tmp_path)
    (tmp_path / "c1.db").write_bytes(b'x"CommandLine":"rm -rf /tmp/x"y')
    denied = json.dumps({"response": "Ok", "conversation_id": "c1", "denied_actions": [{"display_name": "run_command"}]})
    summary, error, _ = agy.parse_output(0, denied)
    assert error is None and "run_command `rm -rf /tmp/x`" in summary
    assert agy.parse_output(0, json.dumps({"response": "Ok", "conversation_id": "../etc", "denied_actions": [{}]}))[0].endswith("?)")


def test_agy_parse_output_drops_waiting_lines_and_preserves_short_final_turn():
    # Se l'agente ha spiegato il lavoro in un turno e nell'ultimo ha solo detto "Fatto, vedi sopra.",
    # tutto il contenuto valido viene preservato e solo le righe di attesa vengono eliminate.
    raw_response = (
        "Waiting for review completion.\n"
        "Waiting for task 257 to finish.\n"
        "### Riepilogo modifiche\n"
        "Corretto calcolo delle spese escludendo i rimborsi.\n"
        "Fatto, vedi sopra."
    )
    payload = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": raw_response}})
    summary, error, limited = agy.parse_output(0, payload)
    assert error is None and not limited
    assert summary == "### Riepilogo modifiche\nCorretto calcolo delle spese escludendo i rimborsi.\nFatto, vedi sopra."


def test_agy_parse_output_preserves_legitimate_waiting_lines_and_code_blocks():
    # Frasi legittime che iniziano con parole simili non devono essere cancellate.
    raw_response = (
        "Waiting for review completion.\n"
        "Waiting list now sorted by date.\n"
        "I have launched the migration on staging, verify it.\n"
        "Sto eseguendo la migrazione su staging, verificala.\n"
        "```kotlin\n"
        "Waiting for review completion.\n"
        "```"
    )
    payload = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": raw_response}})
    summary, error, limited = agy.parse_output(0, payload)
    assert error is None and not limited
    assert summary == (
        "Waiting list now sorted by date.\n"
        "I have launched the migration on staging, verify it.\n"
        "Sto eseguendo la migrazione su staging, verificala.\n"
        "```kotlin\n"
        "Waiting for review completion.\n"
        "```"
    )


def test_agy_parse_output_fallback_when_only_waiting_lines():
    # Se per assurdo l'intero output fosse solo un messaggio di attesa, non restituisce stringa vuota.
    raw_response = "Waiting for review completion."
    payload = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": raw_response}})
    summary, error, limited = agy.parse_output(0, payload)
    assert error is None and not limited
    assert summary == "Waiting for review completion."


def test_agy_parse_output_real_fixture_with_stream_json():
    # Fixture estratta fedelmente da una sessione reale agy stream-json (es. run 23 / run 24)
    raw = (
        '{"event":"init","init":{"model":"gemini-3.8-flash-high"}}\n'
        '{"event":"step_update","step_update":{"step_index":1,"step_type":"agent_response","text_delta":"Sto eseguendo `./gradlew formatKotlin`"}}\n'
        '{"event":"step_update","step_update":{"step_index":2,"step_type":"tool","tool_name":"run_command"}}\n'
        '{"event":"step_update","step_update":{"step_index":3,"step_type":"agent_response","text_delta":"Waiting for review completion."}}\n'
        '{"event":"step_update","step_update":{"step_index":4,"step_type":"agent_response","text_delta":"### Riepilogo modifiche\\n- Fix applicato."}}\n'
        '{"event":"result","result":{"status":"SUCCESS","response":"Sto eseguendo `./gradlew formatKotlin`\\nWaiting for review completion.\\n### Riepilogo modifiche\\n- Fix applicato."}}\n'
    )
    summary, error, limited = agy.parse_output(0, raw)
    assert error is None and not limited
    assert summary == "### Riepilogo modifiche\n- Fix applicato."


def test_agy_parse_review():
    review = {"verdict": "ok", "summary": "s", "issues": []}
    assert agy.parse_review(0, json.dumps({"structured_output": review})) == (review, None, False)
    assert agy.parse_review(124, "")[1] == "revisore oltre il tempo massimo"
    assert agy.parse_review(3, 'AGY_ERROR: {"code": "QUOTA"}')[2] is True
    assert agy.parse_review(0, "not json")[1].startswith("output del revisore non leggibile")
    assert agy.parse_review(0, json.dumps({"is_error": True, "subtype": "x", "result": "quota"}))[2] is True


def test_agy_parse_structured():
    assert agy.parse_structured(0, json.dumps({"structured_output": {"a": 1}}), "") == {"a": 1}
    assert agy.parse_structured(0, json.dumps({"response": '{"a": 2}'}), "") == {"a": 2}
    with pytest.raises(ProviderError, match="agy -p: "):
        agy.parse_structured(3, "", 'AGY_ERROR: {"code": "X"}')
    with pytest.raises(ProviderError, match="exit 1"):
        agy.parse_structured(1, "", "boom")
    with pytest.raises(ProviderError):
        agy.parse_structured(0, json.dumps({"status": "SUCCESS", "response": "plain text"}), "")
    cmd = agy.build_structured_cmd("m", "sys", "msg", SCHEMA)
    assert cmd[2] == "sys\n\nmsg" and "--json-schema" in cmd and "--sandbox" in cmd


def test_agy_quota_snapshot_and_exhaustion():
    usage = json.dumps({"command": {"data": {"groups": [{"buckets": [
        {"id": "gemini-5h", "remaining_fraction": 0.0, "reset_time": "2026-10-20T20:00:00Z"},
        {"id": "3p-5h", "remaining_fraction": 0.4, "reset_time": "2026-10-20T21:00:00Z"}]}]}}})
    seen = []
    buckets = agy.usage(lambda cmd, cwd, timeout: seen.append(cmd) or (0, usage))
    assert seen[0][:4] == ["agy", "-p", "/usage", "--output-format"]
    assert [b["bucket"] for b in buckets] == ["gemini-5h", "3p-5h"] and buckets[0]["kind"] == "snapshot"
    assert [b["bucket"] for b in agy.exhausted("gemini-3.8-flash-high", buckets)] == ["gemini-5h"]
    assert agy.exhausted("claude-sonnet-4-6", buckets) == []
    assert agy.usage(lambda *a: (1, "garbage")) == []
    assert claude.usage(lambda *a: (0, "")) == [] and claude.exhausted("sonnet", buckets) == []


def test_event_lines_per_provider():
    assert claude.event_lines({"type": "assistant", "message": {"content": [{"type": "text", "text": "ciao"}]}}) == ["💬 ciao"]
    step = {"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE", "tool_name": "run_command",
                                                   "tool_info": {"parameters": {"CommandLine": "ls"}}}}
    assert agy.event_lines(step) == ["$ ls"]
    assert claude.uses_task_suffix is True and agy.uses_task_suffix is False


# --- structured output: nativo, oppure schema nel prompt + validazione + un retry ---

from jarvis.providers.schema import validate
from jarvis.providers.structured import call_structured

OBJ = {"type": "object", "additionalProperties": False, "required": ["n", "kind"],
       "properties": {"n": {"type": "integer", "minimum": 0}, "kind": {"type": "string", "enum": ["a", "b"]},
                      "tags": {"type": "array", "items": {"type": "string"}}, "note": {"type": ["string", "null"]}}}


class FakeProvider(Provider):
    """Provider finto: restituisce le risposte in sequenza e registra i prompt ricevuti."""
    name, binary = "fake", "fake"

    def __init__(self, answers, native=False):
        self.answers, self.prompts = list(answers), []
        self.capabilities = frozenset({"plan_structured"} if native else ())

    def build_structured_cmd(self, model, system, message, schema):
        self.prompts.append(message)
        return ["fake"]

    def parse_structured(self, returncode, stdout, stderr):
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    build_exec_cmd = build_plan_cmd = build_review_cmd = parse_output = parse_review = None
    allowed_commands = lambda self, commands, submodule_paths: []  # noqa: E731


def fake_run(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""))


def test_validate_reports_each_problem_with_its_path():
    assert validate({"n": 1, "kind": "a", "tags": ["x"], "note": None}, OBJ) == []
    errors = validate({"n": -1, "kind": "z", "tags": [1], "extra": 1}, OBJ)
    assert any("minimo" in e for e in errors) and any("valori ammessi" in e for e in errors)
    assert any("$.tags[0]" in e for e in errors) and any("campo non previsto extra" in e for e in errors)
    assert validate({"kind": "a"}, OBJ) == ["$: manca n"]
    assert validate([], OBJ)[0].startswith("$: atteso object")
    assert validate(True, {"type": "integer"})  # bool non è un intero


def test_native_provider_gets_no_schema_in_the_prompt(monkeypatch):
    fake_run(monkeypatch)
    provider = FakeProvider([{"n": 1, "kind": "a"}], native=True)
    assert call_structured(provider, "sys", "msg", OBJ, "m", 5) == {"n": 1, "kind": "a"}  # lo schema lo applica la CLI
    assert provider.prompts == ["msg"]


def test_non_native_provider_gets_the_schema_in_the_prompt(monkeypatch):
    fake_run(monkeypatch)
    provider = FakeProvider([{"n": 1, "kind": "a"}])
    assert call_structured(provider, "sys", "msg", OBJ, "m", 5) == {"n": 1, "kind": "a"}
    assert len(provider.prompts) == 1 and provider.prompts[0].startswith("msg") and '"required"' in provider.prompts[0]


def test_invalid_answer_is_retried_once_with_the_errors(monkeypatch):
    fake_run(monkeypatch)
    provider = FakeProvider([{"n": "x", "kind": "a"}, {"n": 2, "kind": "b"}])
    assert call_structured(provider, "sys", "msg", OBJ, "m", 60) == {"n": 2, "kind": "b"}
    assert len(provider.prompts) == 2 and "$.n" in provider.prompts[1] and "non era valida" in provider.prompts[1]


def test_second_invalid_answer_fails_clearly(monkeypatch):
    fake_run(monkeypatch)
    provider = FakeProvider([{"n": "x", "kind": "a"}, {"kind": "q"}])
    with pytest.raises(ProviderError, match="fake: risposta non conforme.*secondo tentativo"):
        call_structured(provider, "sys", "msg", OBJ, "m", 60)
    assert len(provider.prompts) == 2


def test_provider_errors_are_not_retried(monkeypatch):
    fake_run(monkeypatch)
    provider = FakeProvider([ProviderError("fake: no auth"), {"n": 1, "kind": "a"}])
    with pytest.raises(ProviderError, match="no auth"):
        call_structured(provider, "sys", "msg", OBJ, "m", 5)
    assert len(provider.prompts) == 1


def test_runner_for_uses_the_configured_provider_and_maps_errors(monkeypatch):
    from jarvis import config, planner
    from pathlib import Path
    cfg = config.load(Path(__file__).resolve().parent / "fixtures" / "projects.yaml")
    fake = FakeProvider([ProviderError("fake: boom")])
    monkeypatch.setattr(providers, "get", lambda cli: fake)
    fake_run(monkeypatch)
    with pytest.raises(planner.PlannerError, match="fake: boom"):
        planner.runner_for(cfg, "planner")("s", "m", OBJ, "model", 5)


def test_config_accepts_any_registered_cli_for_planner_and_commands(tmp_path):
    import yaml
    from jarvis import config
    from pathlib import Path
    raw = yaml.safe_load((Path(__file__).resolve().parent / "fixtures" / "projects.yaml").read_text())
    raw["planner"]["executor"] = "antigravity"
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(raw))
    assert config.load(path).planner["executor"] == "antigravity"
    raw["executors"]["antigravity"]["cli"] = "nope"
    path.write_text(yaml.safe_dump(raw))
    with pytest.raises(config.ConfigError, match="cli registrata"):
        config.load(path)
    raw["planner"]["executor"] = "me"  # esecutore umano: nessuna cli
    path.write_text(yaml.safe_dump(raw))
    with pytest.raises(config.ConfigError):
        config.load(path)


def test_native_output_is_validated_without_retry(monkeypatch):
    fake_run(monkeypatch)
    provider = FakeProvider([{"n": "x", "kind": "a"}], native=True)
    with pytest.raises(ProviderError, match="non conforme allo schema: .*\\$\\.n"):
        call_structured(provider, "sys", "msg", OBJ, "m", 5)
    assert len(provider.prompts) == 1


def test_retry_shares_one_time_budget(monkeypatch):
    import jarvis.providers.structured as structured
    fake_run(monkeypatch)
    timeouts = []
    monkeypatch.setattr(structured, "run_structured",
                        lambda provider, system, message, schema, model, timeout: timeouts.append(timeout) or {"n": "x"})
    clock = iter([0, 0, 100, 100, 100])  # deadline, primo giro, secondo giro...
    monkeypatch.setattr(structured.time, "monotonic", lambda: next(clock))
    with pytest.raises(ProviderError, match="anche al secondo tentativo"):
        call_structured(FakeProvider([]), "s", "m", OBJ, "model", 150)
    assert timeouts == [150, 50]  # il retry riceve solo il tempo che resta
    clock = iter([0, 0, 140, 140])
    timeouts.clear()
    monkeypatch.setattr(structured.time, "monotonic", lambda: next(clock))
    with pytest.raises(ProviderError) as e:
        call_structured(FakeProvider([]), "s", "m", OBJ, "model", 150)
    assert timeouts == [150] and "secondo tentativo" not in str(e.value)  # restano 10s: niente retry


def test_example_config_for_the_open_source_repo_loads():
    from pathlib import Path
    from jarvis import config
    root = Path(__file__).resolve().parent.parent
    cfg = config.load(next(p for p in (root / "config" / "projects.example.yaml",
                                       root / "oss-template" / "config" / "projects.example.yaml") if p.exists()))
    assert cfg.owner_name == "Alex" and cfg.fallback_chain("claude-sonnet") == ["antigravity"]
    assert cfg.counterpart("antigravity") == "claude-sonnet" and cfg.submodule_parent("my-shared") == ("my-service", "libs/shared")


def test_permission_denials_extraction_and_masking(tmp_path, monkeypatch):
    from jarvis.providers.copilot import CopilotProvider
    stream = "\n".join([
        json.dumps({"type": "system", "subtype": "init"}),
        json.dumps({
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "Done",
            "permission_denials": [
                {"tool_name": "Bash", "tool_input": {"command": "curl -H 'Authorization: Bearer secret123' https://x"}},  # gitleaks:allow
                {"tool_name": "Edit", "tool_input": {"file_path": "/wt/proj/a.py"}},
                {"tool_name": "Bash", "tool_input": {"command": "curl -H 'Authorization: Bearer secret123' https://x"}},  # gitleaks:allow
                "raw denial",
            ],
        }),
    ])
    denials = claude.permission_denials(stream, root="/wt/proj")
    assert len(denials) == 3
    assert denials[0].startswith("Bash: curl -H 'Authorization: ***") and "secret123" not in denials[0]
    assert denials[1] == "Edit: a.py"
    assert denials[2] == "raw denial"
    assert claude.permission_denials("not json") == []

    monkeypatch.setattr("jarvis.providers.agy.AGY_CONVERSATIONS", tmp_path)
    (tmp_path / "c2.db").write_bytes(b'x"CommandLine":"rm -rf /tmp/foo"y')
    agy_out = json.dumps({"event": "result", "result": {
        "status": "SUCCESS", "response": "Ok", "conversation_id": "c2",
        "denied_actions": [{"display_name": "run_command"}],
    }})
    assert agy.permission_denials(agy_out) == ["run_command: rm -rf /tmp/foo"]
    assert agy.permission_denials(json.dumps({"response": "Ok"})) == []
    assert CopilotProvider().permission_denials("{}") == []


def test_provider_probe_commands_and_parsing():
    from pathlib import Path
    fixtures = Path(__file__).resolve().parent / "fixtures" / "providers"
    claude = providers.get("claude")
    cmd = claude.build_probe_cmd("sonnet", "ping")
    assert cmd[:4] == ["claude", "-p", "ping", "--model"] and "sonnet" in cmd
    assert "--no-session-persistence" in cmd and "--tools" in cmd
    assert claude.parse_probe(0, (fixtures / "claude" / "json_output.json").read_text(), "") is None
    assert "login expired" in claude.parse_probe(
        1, json.dumps({"is_error": True, "subtype": "error", "result": "login expired"}), "")
    assert "usage limit" in claude.parse_probe(
        0, json.dumps({"is_error": False, "result": "Claude AI usage limit reached"}), "")

    agy = providers.get("agy")
    acmd = agy.build_probe_cmd("gemini-3.8-flash-high", "ping")
    assert acmd[:4] == ["agy", "-p", "ping", "--model"] and "--mode" in acmd and "--sandbox" in acmd
    assert agy.parse_probe(0, (fixtures / "agy" / "json_output.json").read_text(), "") is None
    assert "model retired" in agy.parse_probe(3, 'AGY_ERROR: {"error":"model retired"}', "")
    assert agy.parse_version("1.5.27\n") == "1.5.27"
    assert agy.parse_version("GitHub Copilot CLI 1.0.120.\nRun 'copilot update' to check.\n") == "GitHub Copilot CLI 1.0.120."


def test_cost_and_max_budget_capabilities_and_parsing():
    from pathlib import Path
    fix = Path(__file__).resolve().parent / "fixtures" / "providers"
    assert {"cost", "max_budget"} <= claude.capabilities
    assert "cost" not in agy.capabilities and "max_budget" not in agy.capabilities
    copilot = providers.get("copilot")
    assert "cost" not in copilot.capabilities and "max_budget" not in copilot.capabilities

    assert claude.budget_args(2.5) == ["--max-budget-usd", "2.5"]
    assert claude.budget_args(5.0) == ["--max-budget-usd", "5"]
    assert claude.budget_args(None) == [] and claude.budget_args(0) == []
    assert agy.budget_args(2.5) == [] and copilot.budget_args(2.5) == []

    parsed_json = claude.parse_cost((fix / "claude" / "json_output.json").read_text())
    assert parsed_json == {"cost_usd": 0.0033877, "input_tokens": 33339, "output_tokens": 5}
    parsed_structured = claude.parse_cost((fix / "claude" / "structured_output.json").read_text())
    assert parsed_structured["cost_usd"] == pytest.approx(0.134298)
    assert parsed_structured["input_tokens"] == 33448 and parsed_structured["output_tokens"] == 51

    stream_out = (
        '{"type":"assistant","message":{"content":[{"type":"text","text":"ok"}]}}\n'
        + (fix / "claude" / "json_output.json").read_text()
    )
    assert claude.parse_cost(stream_out) == parsed_json
    assert claude.parse_cost("not json") is None
    assert agy.parse_cost((fix / "agy" / "json_output.json").read_text()) is None
    assert copilot.parse_cost((fix / "copilot" / "jsonl_output.jsonl").read_text()) is None


def test_claude_error_max_budget_usd_is_not_rate_limited():
    payload = json.dumps({
        "type": "result",
        "is_error": True,
        "subtype": "error_max_budget_usd",
        "total_cost_usd": 1.02,
        "result": "Exceeded USD budget limit ($1.00)",
    })
    summary, error, limited = claude.parse_output(1, payload)
    assert limited is False and "budget" in error.lower() and summary == "Exceeded USD budget limit ($1.00)"
    assert claude.parse_cost(payload)["cost_usd"] == 1.02

    review, r_err, r_limited = claude.parse_review(1, payload)
    assert review is None and r_limited is False and "budget" in r_err.lower()


def test_agy_default_omits_model_flag_and_maps_quota():
    for cmd in (
        agy.build_exec_cmd({"model": "default"}, "hi", commands=[], skip_permissions=True, timeout_minutes=10),
        agy.build_exec_cmd({"model": ""}, "hi", commands=[], skip_permissions=False, timeout_minutes=10),
        agy.build_plan_cmd({"model": "DEFAULT"}, "plan it", timeout_minutes=5),
        agy.build_review_cmd({"model": "default"}, "rev", schema={"type": "object"}, timeout_minutes=5),
        agy.build_structured_cmd("default", "sys", "msg", {"type": "object"}),
        agy.build_probe_cmd("default", "ping"),
        agy.build_probe_cmd("", "ping"),
    ):
        assert "--model" not in cmd

    buckets = [
        {"bucket": "gemini-5h", "remaining_fraction": 0.0, "reset_at": "2026-10-20T20:00:00Z"},
        {"bucket": "3p-5h", "remaining_fraction": 0.5, "reset_at": "2026-10-20T21:00:00Z"},
    ]
    assert [b["bucket"] for b in agy.exhausted("default", buckets)] == ["gemini-5h"]
    assert [b["bucket"] for b in agy.exhausted("", buckets)] == ["gemini-5h"]


def test_agy_parse_models_fixture_and_noise():
    from pathlib import Path
    raw = (Path(__file__).resolve().parent / "fixtures" / "providers" / "agy" / "models_output.txt").read_text()
    noisy = "\x1b[36mloading\x1b[0m\r⠋ Fetching available models...\r" + raw + "\n\nheader line\n"
    expected = [
        "gemini-4-neon-high",
        "gemini-4-neon-xhigh",
        "gemini-4-neon-medium",
        "gemini-4-neon-low",
        "gemini-4-carbon-medium",
        "gemini-4-carbon-high",
        "gemini-4-carbon-low",
        "gemini-4-hydrogen-high",
        "gemini-4-hydrogen-xhigh",
        "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-low",
        "gemini-pro-orchestrator-neon",
        "gemini-pro-orchestrator",
        "gemini-pro-orchestrator-argon",
        "claude-opus-5-5-low",
        "claude-opus-5-5-medium",
        "claude-opus-5-5-high",
        "claude-sonnet-5-5-low",
        "claude-sonnet-5-5-medium",
        "claude-sonnet-5-5-high",
    ]
    assert agy.parse_models(raw) == expected
    assert agy.parse_models(noisy) == expected
    assert agy.list_models_cmd() == ["agy", "models"]


def test_agy_resolve_model_cases():
    from pathlib import Path
    raw = (Path(__file__).resolve().parent / "fixtures" / "providers" / "agy" / "models_output.txt").read_text()
    avail = agy.parse_models(raw)

    assert agy.resolve_model("default", avail) == ("", None)
    assert agy.resolve_model("DEFAULT", avail) == ("", None)
    assert agy.resolve_model("gemini-4-carbon-high", avail) == ("gemini-4-carbon-high", None)
    assert agy.resolve_model("carbon-high", None) == ("carbon-high", None)
    assert agy.resolve_model("carbon-high", avail) == ("gemini-4-carbon-high", None)
    assert agy.resolve_model("carbon-medium", avail) == ("gemini-4-carbon-medium", None)
    assert agy.resolve_model("claude-sonnet-high", avail) == ("claude-sonnet-5-5-high", None)

    upgraded, err = agy.resolve_model("carbon-high", [*avail, "gemini-5-carbon-high"])
    assert err is None and upgraded == "gemini-5-carbon-high"

    res_amb, err_amb = agy.resolve_model("carbon", avail)
    assert res_amb is None and "ambiguous" in err_amb and "gemini-4-carbon-high" in err_amb

    res_ret, err_ret = agy.resolve_model("gemini-3.8-flash-high", avail)
    assert res_ret is None and "not found" in err_ret and "gemini-4-carbon-high" in err_ret


def test_agy_parse_probe_and_parse_output_error_and_success_regression():
    from pathlib import Path
    ok_payload = (Path(__file__).resolve().parent / "fixtures" / "providers" / "agy" / "json_output.json").read_text()
    assert agy.parse_probe(0, ok_payload, "") is None
    assert agy.parse_output(0, ok_payload) == ("PONG", None, False)

    err_payload = json.dumps({
        "conversation_id": "",
        "status": "ERROR",
        "response": "",
        "error": 'invalid model selection (--model "gemini-3.8-flash-high"): not recognized\nAvailable models:\n  ...',
    })
    probe_err = agy.parse_probe(1, err_payload, "")
    assert probe_err and "invalid model selection" in probe_err

    summary, out_err, limited = agy.parse_output(1, err_payload)
    assert summary == "" and limited is False and "invalid model selection" in out_err
