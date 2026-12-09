"""Interfaccia comune per i classificatori decisionali opzionali (System One)."""

from abc import ABC, abstractmethod
import logging

log = logging.getLogger(__name__)


class ClassifierError(RuntimeError):
    """Errore nella chiamata o nella risposta di un classificatore."""


def noul(instructions: str) -> dict:
    """Domanda binaria (probabilità sì/no in [0, 1])."""
    return {"type": "noul", "instructions": instructions}


def choice(instructions: str, criteria: dict[str, str]) -> dict:
    """Domanda a scelta multipla su un insieme chiuso di opzioni."""
    return {"type": "choice", "instructions": instructions, "criteria": criteria}


class Classifier(ABC):
    name: str
    env_var: str = ""

    @abstractmethod
    def evaluate(self, state: dict | str, questions: dict[str, dict]) -> dict[str, dict]:
        """Valuta `state` rispetto a `questions` e restituisce la mappa `answers`."""

    def safe_evaluate(
        self, state: dict | str, questions: dict[str, dict], *, context: str = ""
    ) -> dict[str, dict] | None:
        """Wrapper fail-open: logga eventuali errori senza credenziali e restituisce None."""
        try:
            return self.evaluate(state, questions)
        except (ClassifierError, OSError, ValueError, KeyError) as e:
            label = f" ({context})" if context else ""
            log.warning("classifier %s%s: %s", self.name, label, e)
            return None
