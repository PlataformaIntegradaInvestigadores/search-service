"""Local Spanish -> English translation of search queries.

Articles, authors and their embeddings are indexed in English, so Spanish queries
are translated before searching. That used to go through Google's free web
translator (deep-translator), which rate-limits per IP: once the server was
blocked, author search failed with 503 and article search silently matched the
Spanish text against English documents.

The translation now runs in the process with Helsinki-NLP/opus-mt-es-en converted
to CTranslate2 int8: about 80 MB on disk and 15-50 ms per query on CPU. The Docker
image builds the model under /opt/models (outside /app, which the server
bind-mounts). Language detection uses lingua restricted to English and Spanish,
which is reliable on two-word queries where langdetect was not.

Both libraries are imported on first use, not at import time: Gunicorn imports
this module in the master before forking, and the models must load in each
worker (see ``apps/search_engine/application/preload.py``).
"""

import logging
import os
import re
import threading
from collections.abc import Callable, Sequence
from difflib import SequenceMatcher
from functools import lru_cache

from nltk.corpus import stopwords

logger = logging.getLogger(__name__)

DEFAULT_MODEL_DIR = "/opt/models/opus-mt-es-en"
ENGLISH = "en"
SPANISH = "es"

# Codes with digits must survive translation; the model garbles some of them
# ("COVID-19" -> "CIVID-19"). Acronyms are left to the model ("ONU" -> "UN").
_CODE = re.compile(r"(?<![\w-])[\w-]*\d[\w-]*")
_LETTER = re.compile(r"[^\W\d_]")
_WORD = re.compile(r"[^\W\d_]+")
_TOKEN = re.compile(r"[\w-]+")
# How close an output token must be to a source code to be taken as its garbling.
_CODE_SIMILARITY = 0.6

Engine = Callable[[Sequence[str]], list[str]]


class TranslationUnavailableError(RuntimeError):
    """The translation model could not be loaded in this process."""


def _restore_codes(source: str, translation: str) -> str:
    """Put back the source codes the model changed, in place of their garbling."""
    for code in dict.fromkeys(_CODE.findall(source)):
        if code in translation:
            continue
        candidates = [
            (SequenceMatcher(None, token.lower(), code.lower()).ratio(), token)
            for token in _TOKEN.findall(translation)
        ]
        score, token = max(candidates, default=(0.0, ""))
        if score >= _CODE_SIMILARITY:
            translation = re.sub(
                rf"(?<![\w-]){re.escape(token)}(?![\w-])", code, translation, count=1
            )
    return translation


@lru_cache(maxsize=1)
def _spanish_only_stopwords() -> frozenset[str]:
    """Spanish function words that are not English words ("de", "en", "para")."""
    return frozenset(stopwords.words("spanish")) - frozenset(stopwords.words("english"))


def _marian_engine(model_dir: str) -> Engine:
    import ctranslate2
    from transformers import MarianTokenizer

    tokenizer = MarianTokenizer.from_pretrained(model_dir)
    translator = ctranslate2.Translator(
        model_dir,
        device="cpu",
        compute_type="int8",
        inter_threads=1,
        intra_threads=int(os.environ.get("QUERY_TRANSLATION_THREADS", "2")),
    )

    def translate(texts: Sequence[str]) -> list[str]:
        batch = [tokenizer.convert_ids_to_tokens(tokenizer.encode(t)) for t in texts]
        results = translator.translate_batch(
            batch, beam_size=2, max_decoding_length=128
        )
        return [
            tokenizer.decode(
                tokenizer.convert_tokens_to_ids(result.hypotheses[0]),
                skip_special_tokens=True,
            )
            for result in results
        ]

    return translate


def _lingua_detector() -> Callable[[str], str | None]:
    from lingua import Language, LanguageDetectorBuilder

    detector = LanguageDetectorBuilder.from_languages(
        Language.ENGLISH, Language.SPANISH
    ).build()
    codes = {Language.ENGLISH: ENGLISH, Language.SPANISH: SPANISH}

    def detect(text: str) -> str | None:
        return codes.get(detector.detect_language_of(text))

    return detect


class QueryTranslator:
    """Detects Spanish queries and translates them to English, in the process.

    ``translate`` never raises: if the model is missing it logs once and returns
    the original text, so a search still answers (in Spanish) instead of failing.
    """

    def __init__(
        self,
        model_dir: str | None = None,
        engine_factory: Callable[[str], Engine] = _marian_engine,
        detector_factory: Callable[[], Callable[[str], str | None]] = (
            _lingua_detector
        ),
        cache_size: int = 1024,
    ) -> None:
        self.model_dir = model_dir or os.environ.get(
            "QUERY_TRANSLATION_MODEL_DIR", DEFAULT_MODEL_DIR
        )
        self._engine_factory = engine_factory
        self._detector_factory = detector_factory
        self._engine: Engine | None = None
        self._detector: Callable[[str], str | None] | None = None
        self._unavailable = False
        self._lock = threading.Lock()
        # Failures raise, and lru_cache does not keep raised calls.
        self._translate_cached = lru_cache(maxsize=cache_size)(self._translate)

    def warm_up(self) -> bool:
        """Load the detector and the model now. Returns True when both are ready."""
        try:
            self._load_detector()
        except Exception:
            logger.exception("No se pudo cargar el detector de idioma")
            return False
        try:
            self._load_engine()
        except TranslationUnavailableError:
            return False
        return True

    def detect_language(self, text: str) -> str:
        """``"es"`` or ``"en"``. Unclear text counts as English (not translated)."""
        words = {word.lower() for word in _WORD.findall(text)}
        # Mixed queries such as "deep learning en salud" read as English to lingua.
        if words & _spanish_only_stopwords():
            return SPANISH
        try:
            language = self._load_detector()(text)
        except Exception:
            logger.warning(
                "No se pudo detectar el idioma de la consulta", exc_info=True
            )
            return ENGLISH
        return language or ENGLISH

    def translate(self, text: str) -> str:
        """Spanish -> English; ``text`` unchanged if the model is unavailable."""
        if not _LETTER.search(text):
            return text
        try:
            return self._translate_cached(text.strip())
        except TranslationUnavailableError:
            return text
        except Exception:
            logger.exception("Fallo la traduccion local de la consulta")
            return text

    def _translate(self, text: str) -> str:
        # The whole query goes in one piece: split around codes, short fragments
        # translate badly ("en Ecuador" -> "correspondent in Ecuador").
        return _restore_codes(text, self._load_engine()([text])[0])

    def _load_detector(self) -> Callable[[str], str | None]:
        if self._detector is None:
            with self._lock:
                if self._detector is None:
                    self._detector = self._detector_factory()
        return self._detector

    def _load_engine(self) -> Engine:
        if self._engine is not None:
            return self._engine
        with self._lock:
            if self._engine is None:
                if self._unavailable:
                    raise TranslationUnavailableError(self.model_dir)
                try:
                    self._engine = self._engine_factory(self.model_dir)
                except Exception as error:
                    self._unavailable = True
                    logger.error(
                        "No se pudo cargar el modelo de traduccion en %s (%s); "
                        "las consultas en espanol se buscaran sin traducir",
                        self.model_dir,
                        error,
                    )
                    raise TranslationUnavailableError(self.model_dir) from error
                logger.info("Modelo de traduccion cargado desde %s", self.model_dir)
        return self._engine


_shared: QueryTranslator | None = None
_shared_lock = threading.Lock()


def get_query_translator() -> QueryTranslator:
    """The process-wide translator, shared by the search paths that translate."""
    global _shared
    if _shared is None:
        with _shared_lock:
            if _shared is None:
                _shared = QueryTranslator()
    return _shared
