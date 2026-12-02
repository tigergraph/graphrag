"""Tokenizer for BM25 keyword search over document chunks.

The graphrag service tokenizes each chunk's text when it builds a graph's
keyword index (``supportai.keyword_index``), and tokenizes the question the
same way at search time. Nothing is stored in the graph.

The tokenizer needs no dictionary:

- Words of scripts that separate words with spaces (Latin, Cyrillic, Greek,
  Arabic, Hebrew, Indic scripts, ...) are kept whole, with their combining
  marks (vowel signs, tone marks). A word joined by "-" or "_" also gives
  its parts.
- Runs of scripts that do not separate words (Chinese, Japanese, Korean,
  Thai, Lao, Khmer, Myanmar) become overlapping pairs of characters; a letter
  and its marks count as one character.
- Text is case folded and NFKC normalized. Arabic and Hebrew vowel points and
  common Arabic letter variants are normalized, so the spellings with and
  without them match.

``Analyzer`` turns tokens into index terms: it stems a word with the Snowball
stemmer of the word's script, or of the documents' language for Latin script
(``detect_language``).
Tokens keep every occurrence, in text order.
"""

from __future__ import annotations

import unicodedata
from collections import Counter
from functools import lru_cache

import regex

# Saved keyword indexes record this; an index from another version is built
# again. Change it whenever tokenize() or Analyzer changes its output.
TOKENIZER_VERSION = "multi-v2"

# Scripts written without spaces between words.
_SEG = (r"\p{Han}\p{Hiragana}\p{Katakana}\p{Hangul}ー々"
        r"\p{Thai}\p{Lao}\p{Khmer}\p{Myanmar}")
_WORD_CHAR = rf"(?:(?![{_SEG}])[\p{{L}}\p{{N}}]\p{{M}}*)"
_TOKEN = regex.compile(rf"(?:[{_SEG}]\p{{M}}*)+|{_WORD_CHAR}+(?:[._\-]{_WORD_CHAR}+)*")
_IS_SEG = regex.compile(rf"[{_SEG}]")
_PARTS = regex.compile(r"[-_]")
_GRAPHEME = regex.compile(r"\X")

# Arabic: harakat, superscript alef and tatweel are dropped; alef forms, ta
# marbuta and alef maqsura are unified. Hebrew: points and cantillation are
# dropped. The combining dot that case folding adds to a Turkish dotted I is
# dropped too.
_DROP = regex.compile(r"[ً-ٰٟـ֑-ׇֽֿׁׂׅׄ̇]")
_ARABIC_MAP = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي"})
# "and" / "so" written before the Arabic article.
_AR_CONJ_ARTICLE = regex.compile(r"^[وف](?=ال..)")

STOPWORDS = frozenset(
    "a an and are as at be by did do does for from how in is it of on or s that "
    "the this to was were what when where which who why with".split()
)


def normalize(text: str) -> str:
    """Case folded, NFKC text with vowel points and letter variants unified."""
    text = unicodedata.normalize("NFKC", text or "").casefold()
    return _DROP.sub("", text).translate(_ARABIC_MAP)


def tokenize(text: str) -> list[str]:
    """Tokens of ``text`` in order, duplicates kept."""
    out: list[str] = []
    for match in _TOKEN.finditer(normalize(text)):
        word = match.group(0)
        if _IS_SEG.match(word):
            chars = _GRAPHEME.findall(word)
            if len(chars) == 1:
                out.append(word)
            else:
                out.extend(chars[i] + chars[i + 1] for i in range(len(chars) - 1))
        elif word not in STOPWORDS:
            out.append(_AR_CONJ_ARTICLE.sub("", word))
            # A compound joined by "-" or "_" is also found by its parts:
            # "headcount-related" by "headcount".
            if "-" in word or "_" in word:
                out.extend(p for p in _PARTS.split(word) if len(p) > 1 and p not in STOPWORDS)
    return out


def is_word(token: str) -> bool:
    """A whole word, not a character pair of a script without spaces."""
    return not _IS_SEG.match(token)


# --------------------------------------------------------------------------
# Stemming
# --------------------------------------------------------------------------

# The Snowball stemmer for each script. Latin text uses the documents'
# language instead; a language written in another script replaces that
# script's default.
_SCRIPT_STEMMER = {
    "Latin": "english",
    "Cyrillic": "russian",
    "Greek": "greek",
    "Arabic": "arabic",
    "Armenian": "armenian",
    "Devanagari": "hindi",
    "Tamil": "tamil",
}
_LANGUAGE_SCRIPT = {
    "russian": "Cyrillic", "serbian": "Cyrillic", "greek": "Greek", "arabic": "Arabic",
    "persian": "Arabic", "armenian": "Armenian", "hindi": "Devanagari",
    "nepali": "Devanagari", "tamil": "Tamil", "yiddish": "Hebrew",
}
_SCRIPTS = tuple(dict.fromkeys(list(_SCRIPT_STEMMER) + list(_LANGUAGE_SCRIPT.values())))
_SCRIPT_RE = {s: regex.compile(rf"\p{{Script={s}}}") for s in _SCRIPTS}
_HAS_DIGIT = regex.compile(r"\p{N}")
DEFAULT_LANGUAGE = "english"


def stem_languages() -> list[str]:
    """The Snowball languages an ``Analyzer`` accepts, besides ``none``."""
    import snowballstemmer
    return sorted(a for a in snowballstemmer.algorithms() if a not in ("porter", "dutch_porter"))


def script_of(token: str) -> str | None:
    for ch in token:
        for name, pattern in _SCRIPT_RE.items():
            if pattern.match(ch):
                return name
        if ch.isalpha():
            return None
    return None


@lru_cache(maxsize=None)
def _stemmer(language: str):
    import snowballstemmer
    return snowballstemmer.stemmer(language)


class Analyzer:
    """Turns text into index terms: tokens, stemmed by the language of their
    script. ``language`` is the Snowball language for Latin text, or for the
    script it is written in; ``none`` turns stemming off."""

    def __init__(self, language: str | None = None):
        lang = (language or DEFAULT_LANGUAGE).strip().lower()
        self.language = lang
        self.by_script: dict[str, str] = {}
        if lang != "none":
            self.by_script = dict(_SCRIPT_STEMMER)
            if lang in stem_languages():
                self.by_script[_LANGUAGE_SCRIPT.get(lang, "Latin")] = lang
        self._cache: dict[str, str] = {}

    @property
    def version(self) -> str:
        """What a saved index must match to be used with this analyzer."""
        return f"{TOKENIZER_VERSION}/{self.language}"

    def stem(self, token: str) -> str:
        cached = self._cache.get(token)
        if cached is not None:
            return cached
        out = token
        if is_word(token) and not _HAS_DIGIT.search(token):
            lang = self.by_script.get(script_of(token) or "")
            if lang:
                out = _stemmer(lang).stemWord(token) or token
        if len(self._cache) < 500_000:
            self._cache[token] = out
        return out

    def terms(self, text: str) -> list[str]:
        return [self.stem(t) for t in tokenize(text)]

    def terms_with_words(self, text: str) -> list[tuple[str, str]]:
        """``(term, token)`` pairs, to report a term by the word it came from."""
        return [(self.stem(t), t) for t in tokenize(text)]


# --------------------------------------------------------------------------
# Language of Latin-script text
# --------------------------------------------------------------------------

# Frequent short words of each Latin-script Snowball language. The language
# whose words occur most often in a graph's text stems its Latin-script words.
_FUNCTION_WORDS = {
    "english": "the and of to in is that for with was are it on as be by this have from",
    "french": "le la les des et est une du dans pour que qui sur pas au avec ce sont",
    "german": "der die das und ist nicht mit den von zu ein eine sich auf dem des im",
    "spanish": "el los las del que en es por una con para se al como más pero su",
    "italian": "il della che di per non una sono con gli del le nel alla anche questo",
    "portuguese": "os das não uma para com que do da em ao pelo são mais como",
    "dutch": "de het een van en niet zijn op voor met dat dit ook wordt bij",
    "swedish": "och att det som är för på med inte av den till har jag",
    "norwegian": "og det er som på til ikke med av for har jeg ble",
    "danish": "og det er at til ikke med af for den som har var",
    "finnish": "ja on ei että se oli mutta kun hän myös ovat tämä",
    "indonesian": "yang dan di dengan untuk dari ini itu tidak dalam akan pada",
    "turkish": "ve bir bu ile için da de olarak çok daha gibi",
    "romanian": "și în la cu nu este sunt pentru care pe din",
    "hungarian": "az és hogy nem egy is van meg ez",
    "catalan": "els amb per és dels una del al",
    "czech": "je se na že jako ale jsou být",
    "polish": "się na że nie jest jak oraz być",
    "irish": "agus an na ar le go is ag",
    "lithuanian": "ir yra kad su ar bet tai",
    "estonian": "ja on ei et see oli kui ka",
    "basque": "eta da ez du bat ere ditu",
}
_LATIN_WORD = regex.compile(r"\p{Script=Latin}[\p{Script=Latin}\p{M}]*")
_DETECT_SAMPLE = 2000      # characters read from each text
_DETECT_MIN_HITS = 20      # fewer hits than this: the default language


def detect_language(texts) -> str:
    """The Snowball language of most of the Latin-script words in ``texts``;
    ``english`` when there is too little Latin-script text to tell."""
    available = set(stem_languages())
    langs_of: dict[str, list[str]] = {}
    for lang, ws in _FUNCTION_WORDS.items():
        if lang in available:
            for w in ws.split():
                langs_of.setdefault(w, []).append(lang)
    counts: Counter = Counter()
    for text in texts:
        counts.update(_LATIN_WORD.findall(text[:_DETECT_SAMPLE].casefold()))
    hits: Counter = Counter()
    for word, n in counts.items():
        for lang in langs_of.get(word, ()):
            hits[lang] += n
    if not hits:
        return DEFAULT_LANGUAGE
    best, n = hits.most_common(1)[0]
    return best if n >= _DETECT_MIN_HITS else DEFAULT_LANGUAGE
