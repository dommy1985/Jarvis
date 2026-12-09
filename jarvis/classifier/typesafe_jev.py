"""Backend TypeSafe AI Jev su HTTP REST (sola stdlib)."""

import json
import urllib.error
import urllib.request

from jarvis import redact
from jarvis.classifier.base import Classifier, ClassifierError

DEFAULT_BASE_URL = "https://api.typesafe.ai"
DEFAULT_MODEL = "jev-1.14.0"
DEFAULT_TIMEOUT = 2.0
MAX_STATE_CHARS = 24_000


def _truncate_state(state: dict | str) -> dict | str:
    if isinstance(state, str):
        return state[:MAX_STATE_CHARS]
    serialized = json.dumps(state, ensure_ascii=False)
    if len(serialized) <= MAX_STATE_CHARS:
        return state
    return serialized[:MAX_STATE_CHARS]


class TypeSafeJevClassifier(Classifier):
    name = "typesafe_jev"
    env_var = "TYPESAFE_API_KEY"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEFAULT_MODEL,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
    ):
        if not api_key or not api_key.strip():
            raise ValueError("TYPESAFE_API_KEY mancante")
        clean_url = base_url.strip().rstrip("/")
        if not clean_url.startswith("https://"):
            raise ValueError("TypeSafe Jev base_url deve usare https://")
        self.api_key = api_key.strip()
        self.model = model
        self.base_url = clean_url
        self.timeout = float(timeout)

    def evaluate(self, state: dict | str, questions: dict[str, dict]) -> dict[str, dict]:
        payload = {
            "model": self.model,
            "state": _truncate_state(state),
            "questions": questions,
        }
        req = urllib.request.Request(
            f"{self.base_url}/v1/systemone",
            method="POST",
            data=json.dumps(payload, ensure_ascii=False).encode(),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "User-Agent": "jarvis",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as e:
            detail = redact.mask(e.read().decode(errors="replace")[:300]).replace(self.api_key, "***")
            raise ClassifierError(f"TypeSafe Jev HTTP {e.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            msg = str(e).replace(self.api_key, "***")
            raise ClassifierError(f"TypeSafe Jev network error: {msg}") from None
        except json.JSONDecodeError:
            raise ClassifierError("TypeSafe Jev invalid JSON response") from None

        if not isinstance(data, dict) or not isinstance(data.get("answers"), dict):
            raise ClassifierError("TypeSafe Jev missing answers")
        return data["answers"]
