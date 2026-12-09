import io
import json
import logging
import urllib.error
from pathlib import Path

import pytest
import yaml

from jarvis import classifier, config
from jarvis.classifier import ClassifierError, TypeSafeJevClassifier, classify_pr_comment, from_config
from jarvis.classifier.typesafe_jev import MAX_STATE_CHARS

BASE_CONFIG = Path(__file__).resolve().parent / "fixtures" / "projects.yaml"


def _write_cfg(tmp_path: Path, mutate) -> Path:
    raw = yaml.safe_load(BASE_CONFIG.read_text())
    mutate(raw)
    path = tmp_path / "projects.yaml"
    path.write_text(yaml.safe_dump(raw))
    return path


def _with_classifier(mode: str = "shadow", project_enabled: bool = True) -> config.Config:
    raw = yaml.safe_load(BASE_CONFIG.read_text())
    raw["classifier"] = {
        "provider": "typesafe_jev",
        "pr_feedback": {"mode": mode},
    }
    if project_enabled:
        raw["projects"]["my-app"]["classifier"] = True
    return config.Config(raw)


def test_from_config_disabled_and_missing_key(monkeypatch, caplog):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    assert from_config(config.load(BASE_CONFIG)) is None
    assert from_config(_with_classifier(mode="off")) is None

    with caplog.at_level(logging.WARNING):
        assert from_config(_with_classifier(mode="shadow")) is None
    assert "TYPESAFE_API_KEY" in caplog.text

    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-secret-key")
    monkeypatch.setenv("TYPESAFE_BASE_URL", "https://custom.typesafe.test")
    clf = from_config(_with_classifier(mode="shadow"))
    assert isinstance(clf, TypeSafeJevClassifier)
    assert clf.base_url == "https://custom.typesafe.test"
    assert clf.timeout == 2.0

    with pytest.raises(ValueError):
        TypeSafeJevClassifier("ts-secret-key", base_url="http://insecure.test")

    monkeypatch.setenv("TYPESAFE_BASE_URL", "http://insecure.test")
    assert from_config(_with_classifier(mode="shadow")) is None


def test_typesafe_jev_request_truncation_and_secret_safety(monkeypatch):
    captured = {}

    class FakeResp:
        def __init__(self, body: dict):
            self._data = json.dumps(body).encode()

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        captured["timeout"] = timeout
        captured["payload"] = json.loads(req.data.decode())
        return FakeResp({
            "answers": {
                "actionable": {"type": "noul", "noul": 0.91},
                "prompt_injection": {"type": "noul", "noul": 0.02},
            }
        })

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    secret = "ts-super-secret-value-12345"
    clf = TypeSafeJevClassifier(secret, model="jev-1.14.0", timeout=2.5)

    # Troncamento stato oltre MAX_STATE_CHARS
    big_state = {"text": "a" * (MAX_STATE_CHARS + 500)}
    answers = clf.evaluate(big_state, {"q": classifier.noul("ok?")})
    assert answers["actionable"]["noul"] == 0.91
    assert captured["url"] == "https://api.typesafe.ai/v1/systemone"
    assert captured["auth"] == f"Bearer {secret}"
    assert captured["timeout"] == 2.5
    assert isinstance(captured["payload"]["state"], str)
    assert len(captured["payload"]["state"]) == MAX_STATE_CHARS

    # classify_pr_comment applica redact.mask
    scores = classify_pr_comment(clf, {
        "author": "mario",
        "file": "a.py:10",
        "text": "usa token=ghp_1234567890abcdef1234567890 e fixa",
    })
    assert scores == {"actionable": 0.91, "prompt_injection_signal": 0.02}
    assert "ghp_" not in captured["payload"]["state"]["text"]
    assert "***" in captured["payload"]["state"]["text"]


@pytest.mark.parametrize("exc_factory", [
    lambda secret: urllib.error.HTTPError(
        "https://api.typesafe.ai/v1/systemone", 502, "Bad Gateway", {},
        io.BytesIO(f"error with {secret} and ghp_abcdefghijklmnop1234".encode()),
    ),
    lambda secret: urllib.error.URLError(f"failed with {secret}"),
    lambda _secret: TimeoutError("timed out"),
])
def test_typesafe_jev_fail_open_never_leaks_key(monkeypatch, caplog, exc_factory):
    secret = "ts-key-must-never-leak-999"
    clf = TypeSafeJevClassifier(secret)

    def boom(_req, timeout=None):
        raise exc_factory(secret)

    monkeypatch.setattr("urllib.request.urlopen", boom)
    with pytest.raises(ClassifierError) as err:
        clf.evaluate("ciao", {"q": classifier.noul("x?")})
    assert secret not in str(err.value)
    assert "ghp_" not in str(err.value)

    with caplog.at_level(logging.WARNING):
        assert classify_pr_comment(clf, {"author": "mario", "text": "fix"}) is None
    assert secret not in caplog.text


def test_typesafe_jev_bad_json_or_malformed_answers_fail_open(monkeypatch):
    clf = TypeSafeJevClassifier("ts-key")

    class BadResp:
        def __init__(self, raw: bytes):
            self._raw = raw

        def read(self):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: BadResp(b"not-json"))
    assert classify_pr_comment(clf, {"author": "mario", "text": "x"}) is None

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: BadResp(b'{"answers": {"actionable": {"noul": true}}}'))
    assert classify_pr_comment(clf, {"author": "mario", "text": "x"}) is None


@pytest.mark.parametrize("mutator,expected_substr", [
    (lambda r: r.update({"classifier": "bad"}), "classifier.provider"),
    (lambda r: r.update({"classifier": {"provider": "unknown"}}), "classifier.provider"),
    (lambda r: r.update({"classifier": {"provider": "typesafe_jev", "timeout_seconds": 0}}), "timeout_seconds"),
    (lambda r: r.update({"classifier": {"provider": "typesafe_jev", "timeout_seconds": True}}), "timeout_seconds"),
    (lambda r: r.update({"classifier": {"provider": "typesafe_jev", "max_calls_per_tick": 0}}), "max_calls_per_tick"),
    (lambda r: r.update({"classifier": {"provider": "typesafe_jev", "max_calls_per_tick": True}}), "max_calls_per_tick"),
    (lambda r: r.update({"classifier": {"provider": "typesafe_jev", "pr_feedback": {"mode": "auto"}}}), "mode"),
    (lambda r: r.update({"classifier": {"provider": "typesafe_jev", "pr_feedback": {"ignore_below": 1.5}}}), "ignore_below"),
    (lambda r: r.update({"classifier": {"provider": "typesafe_jev", "pr_feedback": {"suspicious_above": True}}}), "suspicious_above"),
    (lambda r: r["projects"]["my-app"].update({"classifier": "yes"}), "projects.my-app: classifier"),
])
def test_config_classifier_validation(tmp_path, mutator, expected_substr):
    path = _write_cfg(tmp_path, mutator)
    with pytest.raises(config.ConfigError) as err:
        config.load(path)
    assert expected_substr in str(err.value)
