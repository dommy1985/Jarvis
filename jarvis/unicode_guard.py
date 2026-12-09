"""Rilevamento di controlli bidi e caratteri tag Unicode nascosti nelle anteprime."""

import re

# Controlli bidi (U+202A–U+202E, U+2066–U+2069) e caratteri tag (U+E0000–U+E007F): possono far apparire
# su Telegram un testo diverso da quello eseguito (es. testo invertito o istruzioni invisibili).
HIDDEN_UNICODE = re.compile(r"[\u202a-\u202e\u2066-\u2069\U000e0000-\U000e007f]")


def find_hidden_unicode(value: object) -> str | None:
    """Restituisce il primo code point nascosto (es. 'U+202E') trovato ricorsivamente in `value`, o None."""
    if isinstance(value, str):
        m = HIDDEN_UNICODE.search(value)
        return f"U+{ord(m.group(0)):04X}" if m else None
    if isinstance(value, dict):
        for v in value.values():
            if code := find_hidden_unicode(v):
                return code
    elif isinstance(value, (list, tuple)):
        for v in value:
            if code := find_hidden_unicode(v):
                return code
    return None
