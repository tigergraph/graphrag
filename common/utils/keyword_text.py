# Copyright (c) 2026 TigerGraph, Inc.
#
# This program may be redistributed and/or modified under the terms of the GNU
# Affero General Public License as published by the Free Software Foundation,
# either version 3 of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU Affero General Public License for more
# details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""Text facts that the keyword index collects when it is built: the
abbreviations a document defines, and the initials of the names in it."""

from __future__ import annotations

import unicodedata

import regex

# "(ROE)" or "（ROE）": 2 to 10 characters, at least two capital letters.
_SEG_CLASS = (r"\p{Han}\p{Hiragana}\p{Katakana}\p{Hangul}ー々"
              r"\p{Thai}\p{Lao}\p{Khmer}\p{Myanmar}")
_SEG_CHAR = regex.compile(rf"[{_SEG_CLASS}]")
# The abbreviation itself is in a script with spaces: "ROE", not "AI等".
_ABBR_CHAR = rf"(?:(?![{_SEG_CLASS}])[\p{{L}}\p{{N}}&\-])"
_PAREN = regex.compile(rf"[(（]\s*((?![{_SEG_CLASS}])[\p{{Lu}}\p{{N}}]{_ABBR_CHAR}{{1,9}})\s*[)）]")
_KANA = regex.compile(r"\p{Hiragana}")
_WORD = regex.compile(r"[\p{L}\p{N}][\p{L}\p{M}\p{N}'’\-]*")
# A long form does not cross these.
_STOP = regex.compile(r"[.;:!?。、，；：！？\n\r()（）\[\]]")
_MAX_SEG_LONG_FORM = 20


def _capitals(abbr: str) -> int:
    return sum(1 for c in abbr if c.isupper())


def _seg_long_form(before: str) -> str:
    """The run of space-less script right before the parenthesis. For
    Japanese, the run starts after its last hiragana, so a particle and the
    words before it stay out: 当社の自己資本利益率 gives 自己資本利益率."""
    run = []
    for ch in reversed(before.rstrip()):
        if not _SEG_CHAR.match(ch):
            break
        run.append(ch)
    text = "".join(reversed(run))[-_MAX_SEG_LONG_FORM:]
    kana = [m.end() for m in _KANA.finditer(text)]
    if kana:
        text = text[kana[-1]:]
    return text if len(text) >= 2 else ""


def _word_long_form(abbr: str, before: str) -> str:
    """Schwartz-Hearst: the shortest run of words before the parenthesis
    whose letters contain the abbreviation's letters in order, with the first
    letter at the start of a word."""
    words = _WORD.findall(before)
    letters = [c.lower() for c in abbr if c.isalnum()]
    if not letters or not words:
        return ""
    words = words[-min(len(letters) + 5, len(letters) * 2):]
    text = " ".join(words)
    s, l = len(letters) - 1, len(text) - 1
    while s >= 0:
        c = letters[s]
        while l >= 0 and (text[l].lower() != c or (s == 0 and l > 0 and text[l - 1].isalnum())):
            l -= 1
        if l < 0:
            return ""
        l -= 1
        s -= 1
    start = text.rfind(" ", 0, l + 1) + 1
    long_form = text[start:].strip()
    if len(long_form.split()) < 2 or long_form.lower() == abbr.lower():
        return ""
    return long_form


def find_abbreviations(text: str) -> list[tuple[str, str]]:
    """``(abbreviation, long form)`` pairs that ``text`` defines, as in
    "Return on Equity (ROE)" or 自己資本利益率（ROE）."""
    out = []
    text = unicodedata.normalize("NFKC", text or "")
    for m in _PAREN.finditer(text):
        abbr = m.group(1)
        if _capitals(abbr) < 2:
            continue
        start = m.start()
        stop = max((s.end() for s in _STOP.finditer(text, max(0, start - 200), start)), default=max(0, start - 200))
        before = text[stop:start]
        if not before.strip():
            continue
        if _SEG_CHAR.match(before.rstrip()[-1:] or " "):
            long_form = _seg_long_form(before)
        else:
            long_form = _word_long_form(abbr, before)
        if long_form:
            out.append((abbr, long_form))
    return out


# --------------------------------------------------------------------------
# Initials of names
# --------------------------------------------------------------------------

# A capitalized word: "Martin", "O'Neil", "Jean-Paul".
_NAME_WORD = regex.compile(r"\p{Lu}[\p{L}\p{M}'’\-]*\p{Ll}[\p{L}\p{M}'’\-]*")
_ANY_WORD = regex.compile(r"[\p{L}\p{M}\p{N}'’\-]+\.?|&")
_SENTENCE_END = regex.compile(r"[.!?。！？:;]\s*$|\n")
# Small words inside a name: "Bank of Japan", "Ludwig van Beethoven".
_NAME_LINKS = frozenset("of for the de da del der di du la le van von &".split())
_MIN_NAME_WORDS, _MAX_NAME_WORDS = 2, 4


def _initials(words: list[str]) -> list[str]:
    capital = "".join(w[0] for w in words if w.casefold() not in _NAME_LINKS)
    every = "".join(w[0] for w in words if w != "&")
    return list(dict.fromkeys(x.upper() for x in (capital, every)))


def find_name_initials(text: str) -> list[tuple[str, str]]:
    """``(initials, name)`` for each run of 2 to 4 capitalized words in
    ``text``: "Martin Luther King" and "Martin L. King" give ("MLK", ...). A
    run with a small word inside also gives the initials with that word:
    "Bank of Japan" gives "BJ" and "BOJ". At the start of a sentence, the run
    without its first word counts too ("Yesterday Martin Luther King").
    Longer runs, such as title-case headings, give nothing."""
    out: list[tuple[str, str]] = []
    text = unicodedata.normalize("NFKC", text or "")
    run: list[str] = []
    state = {"starts_sentence": True}

    def emit(words: list[str]) -> None:
        while words and words[0].casefold() in _NAME_LINKS:
            words = words[1:]
        while words and words[-1].casefold() in _NAME_LINKS:
            words = words[:-1]
        named = [w for w in words if w.casefold() not in _NAME_LINKS]
        if _MIN_NAME_WORDS <= len(named) <= _MAX_NAME_WORDS:
            name = " ".join(w + "." if len(w) == 1 and w.isupper() else w for w in words)
            for initials in _initials(words):
                if (initials, name) not in out:
                    out.append((initials, name))

    def flush() -> None:
        if run:
            emit(list(run))
            if state["run_starts_sentence"]:
                emit(run[1:])
        run.clear()

    last_end = 0
    for m in _ANY_WORD.finditer(text):
        word = m.group(0)
        gap = text[last_end:m.start()]
        before_end = last_end
        last_end = m.end()
        if gap.strip() or "\n" in gap:
            flush()
        core = word[:-1] if word.endswith(".") else word
        initial = len(core) == 1 and core.isupper() and word.endswith(".")
        if _NAME_WORD.fullmatch(core) or initial:
            if not run:
                state["run_starts_sentence"] = (
                    before_end == 0 or bool(_SENTENCE_END.search(text[:m.start()][-3:])))
            run.append(core)
            if word.endswith(".") and not initial:
                flush()
        elif run and word.casefold() in _NAME_LINKS:
            run.append(word)
        else:
            flush()
    flush()
    return out
