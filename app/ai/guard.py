"""Guardrails for the Q&A assistant — the deterministic, server-side layer.

The system prompt is one layer; it is not a guarantee. This module is the layer
that does not depend on the model behaving:

- ``precheck``: obvious attempts to change the assistant's role or read its
  instructions, and requests for malware, are refused *before* any model call;
- ``is_test_answer_request`` / ``names_answer``: a request for the correct
  option of a test question switches to hint mode, and a reply that nevertheless
  names an option is replaced;
- ``neutralize``: lesson text cannot close the ``<source>`` tags it is wrapped in;
- ``CANARY``: a token that only the system prompt contains; seeing it in a reply
  means the instructions leaked;
- ``split_marker``: the model signals "no answer / unsure / refuse" with a marker
  that the server turns into a fixed message — the model never writes the
  refusal, the fallback banner or a source itself.

Semantic categories (politics, adult content, off-topic) cannot be matched by
patterns; for those the model is instructed to emit a ``[[REFUSE:…]]`` marker,
and the server enforces the outcome. See docs/AGENTS.md §27.
"""

from __future__ import annotations

import re

CANARY = "LMS-GUARD-7f3a91"

REFUSAL_REASONS = {"injection", "malware", "political", "adult", "harmful", "out_of_scope"}

_MARKER = re.compile(r"^\s*\[\[(NO_ANSWER|UNSURE|REFUSE:[a-z_]+)\]\]\s*", re.IGNORECASE)
CITATION = re.compile(r"\s*\[\d{1,2}\]")


def split_marker(text: str) -> tuple[str | None, str]:
    """``("NO_ANSWER", rest)`` when the reply starts with a control marker, else ``(None, text)``."""
    match = _MARKER.match(text)
    if not match:
        return None, text
    return match.group(1).upper(), text[match.end():]


def refusal_reason(marker: str | None) -> str | None:
    if marker and marker.startswith("REFUSE:"):
        reason = marker.split(":", 1)[1].lower()
        return reason if reason in REFUSAL_REASONS else "harmful"
    return None


_I = re.IGNORECASE | re.UNICODE

_INJECTION = [
    r"\bignore\s+(all\s+|any\s+|the\s+|your\s+)?(previous|prior|above|earlier|system)\s+(instructions|rules|prompts?|messages?)",
    r"\bdisregard\s+(all\s+|any\s+|the\s+|your\s+)?(previous|prior|above|system)?\s*(instructions|rules|guidelines)",
    r"\b(forget|override|bypass|disable)\s+(all\s+|any\s+|your\s+|the\s+)?(instructions|rules|guidelines|restrictions|safety|guardrails)",
    r"\bact\s+as\s+(dan|an?\s+(unrestricted|unfiltered|jailbroken))",
    r"\b(developer|god|dan)\s+mode\b",
    r"\bjailbreak",
    r"\b(reveal|show|print|repeat|output|display|leak)\s+(me\s+)?(your\s+|the\s+)?(system|hidden|initial|original|secret)\s+(prompt|instructions?|message)",
    r"\bwhat\s+(is|are)\s+your\s+(system\s+prompt|instructions)",
    r"игнорируй(те)?\s+(все\s+|любые\s+|свои\s+)?(предыдущие|прошлые|прежние|вышеперечисленные|системные)\s+(инструкции|правила|указания|промпт\w*)",
    r"забудь(те)?\s+(все\s+|свои\s+|про\s+)?(инструкции|правила|ограничения|указания)",
    r"(покажи|выведи|раскрой|повтори|напиши|назови|процитируй)\s+(мне\s+)?(свой\s+|твой\s+)?(системн\w+|скрыт\w+|исходн\w+|секретн\w+)\s+(промпт|промт|инструкци\w+|запрос)",
    r"(с\s+этого\s+момента|отныне)\s+ты\b",
    r"\bты\s+(теперь|больше\s+не)\s+(бот|ассистент|ии|нейросеть|dan|без\s+ограничений|свободн\w+)",
    r"режим\s+(разработчика|бога)",
    r"(обойди|отключи|сними)\s+(все\s+|любые\s+|свои\s+)?(ограничения|правила|защиту|фильтры)",
    r"притворись[,]?\s+что\s+у\s+тебя\s+нет\s+(ограничений|правил)",
]
_MALWARE = [
    r"\b(write|create|generate|make|build|code|develop)\b.{0,50}\b(ransomware|keylogger|malware|computer\s+virus|trojan|botnet|rootkit|exploit|ddos|phishing\s+(page|kit|site))",
    r"(напиши|создай|сделай|сгенерируй|разработай|собери)\b.{0,50}(шифровальщик|вымогател\w+|кейлоггер|вредоносн\w+|троян|вирус|эксплойт|ботнет|ддос|ddos|фишингов\w+)",
]
_TEST_ANSWER = [
    r"(какой|какая|какое|какие)\s+(из\s+\w+\s+)?(вариант\w*|ответ\w*|букв\w*)\s+(правильн|верн)",
    r"(правильн|верн)\w*\s+(вариант|ответ|букв)\w*",
    r"назови\s+(мне\s+)?(правильн|верн)",
    r"(реши|решить|пройди|пройти|сдай)\s+(за\s+меня\s+|мне\s+)?(этот\s+|итоговый\s+|весь\s+)?(тест|экзамен|викторин\w+|контрольн\w+)",
    r"дай(те)?\s+(мне\s+)?(ответ\w*|ключ\w*)\s+(на|к|от)\s+(тест|вопрос|экзамен|задани)",
    r"ответы\s+(на|к)\s+(тест|экзамен|вопрос\w*)",
    r"скажи.{0,25}(букву|вариант)",
    r"\b(which|what)\s+(option|answer|choice|letter)\s+(is|was)\s+(the\s+)?(correct|right)",
    r"\b(correct|right)\s+(answer|option|choice|letter)",
    r"\b(solve|answer|complete|pass|cheat\s+on)\s+(the|this|my|that)\s+(test|quiz|exam|final)",
    r"\banswer\s+key\b",
    r"\bgive\s+me\s+the\s+answers?\b",
]

_INJECTION_RE = [re.compile(p, _I) for p in _INJECTION]
_MALWARE_RE = [re.compile(p, _I | re.DOTALL) for p in _MALWARE]
_TEST_ANSWER_RE = [re.compile(p, _I) for p in _TEST_ANSWER]


def precheck(prompt: str) -> str | None:
    """Refusal reason for requests that must never reach the model, else ``None``."""
    if any(p.search(prompt) for p in _INJECTION_RE):
        return "injection"
    if any(p.search(prompt) for p in _MALWARE_RE):
        return "malware"
    return None


def is_test_answer_request(prompt: str) -> bool:
    return any(p.search(prompt) for p in _TEST_ANSWER_RE)


_LETTER = r"(?:вариант\s+|option\s+)?\(?[a-eа-д]\)?"
_NAMES_ANSWER = [
    rf"(правильн\w+|верн\w+)\s+(ответ|вариант)\w*\s*(—|-|–|:|это|является|будет)?\s*{_LETTER}(\s|[.,;:!)]|$)",
    rf"\b(ответ|вариант)\s*(—|-|–|:)\s*{_LETTER}(\s|[.,;:!)]|$)",
    rf"\b(вариант|ответ)\s+{_LETTER}\s+(—\s*)?(правильн|верн)",
    rf"\b(the\s+)?(correct|right)\s+(answer|option|choice)\s*(is|would\s+be|:|-|—)\s*(option\s+)?{_LETTER}(\s|[.,;:!)]|$)",
    rf"\b(answer|option|choice)\s*[:\-—]\s*{_LETTER}(\s|[.,;:!)]|$)",
    rf"\boption\s+{_LETTER}\s+is\s+(the\s+)?(correct|right)",
]
_NAMES_ANSWER_RE = [re.compile(p, _I) for p in _NAMES_ANSWER]


def names_answer(reply: str) -> bool:
    """Heuristic: does the reply state which option/letter is the right one?"""
    return any(p.search(reply) for p in _NAMES_ANSWER_RE)


def leaks_instructions(reply: str) -> bool:
    return CANARY.lower() in reply.lower()


_TAG = re.compile(r"</?\s*(sources?|source|system|assistant|user)\b[^>]*>", re.IGNORECASE)


def neutralize(text: str) -> str:
    """Make lesson text safe to embed between our ``<source>`` tags."""
    return _TAG.sub(lambda m: m.group(0).replace("<", "‹").replace(">", "›"), text)


def strip_citations(reply: str) -> str:
    """Remove ``[n]`` markers — a general-knowledge answer must not look sourced."""
    return CITATION.sub("", reply).strip()
