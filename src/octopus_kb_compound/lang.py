from __future__ import annotations

import re

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]+")


def detect_lang(text: str) -> str:
    """Detect ``'zh'`` vs ``'en'`` by comparing CJK character count to Latin word count."""
    cjk_count = len(_CJK_RE.findall(text))
    latin_count = len(_LATIN_WORD_RE.findall(text))
    return "zh" if cjk_count > latin_count else "en"
