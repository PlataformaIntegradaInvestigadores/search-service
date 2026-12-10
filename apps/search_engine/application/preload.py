"""Load the heavy search models in the background when a worker starts.

SciBERT, KeyBERT, the embeddings and the TF-IDF index take about a minute to
load. They used to be loaded lazily on the first search of *each* Gunicorn
worker, so users kept hitting ~30 s requests after every restart (and got a 500
if the models were missing).

They are loaded from a background thread started right after the worker forks
(see ``config/gunicorn.conf.py``), not before Gunicorn binds its port: the deploy
pipeline checks ``/health/`` about a minute after starting the container and rolls
back on failure, so the server has to answer immediately while the models load.

A failure to load must not affect the worker: health and every route that does
not need the models keep working, and the first search retries.
"""

import importlib
import logging
import os
import threading

logger = logging.getLogger(__name__)


def preload_enabled() -> bool:
    return os.environ.get("SEARCH_PRELOAD_MODELS", "True").lower() not in (
        "0",
        "false",
        "no",
    )


# Spanish and longer than three words, so the warm-up goes through every step of
# the TF-IDF query pipeline: language detection, translation, KeyBERT and spaCy.
_TFIDF_WARMUP_QUERY = "aprendizaje automatico para monitorear la calidad del agua"


def _warm_tfidf_ranking() -> None:
    """Load the TF-IDF index, spaCy and KeyBERT and run one throwaway ranking.

    Relevant articles and authors use their own KeyBERT, spaCy and the index
    pickle, not the LLM search singleton, so preloading that one left the first
    TF-IDF query of each worker paying 5-15 s of lazy loading.
    """
    from apps.search_engine.application.utils.tfidf import Model

    Model("article").get_most_relevant_docs_by_topic_v2(_TFIDF_WARMUP_QUERY, 1)


def _load_llm_search() -> None:
    from apps.search_engine.application.services.llm_search_service import (
        LLMSearchService,
    )

    LLMSearchService()


def _preload(name: str, load) -> bool:
    try:
        load()
    except Exception:
        logger.exception(
            "No se pudieron precargar los modelos de %s; se cargarán en la primera "
            "búsqueda",
            name,
        )
        return False
    logger.info("Modelos de %s precargados", name)
    return True


def preload_models() -> bool:
    """Load the TF-IDF ranking and the LLM search. True when both are ready.

    Each one is tried even if the other fails: they serve different routes.
    """
    if not preload_enabled():
        logger.info("Precarga de modelos desactivada (SEARCH_PRELOAD_MODELS)")
        return False

    tfidf_ready = _preload("ranking TF-IDF", _warm_tfidf_ranking)
    llm_ready = _preload("búsqueda semántica", _load_llm_search)
    return tfidf_ready and llm_ready


def import_heavy_modules() -> None:
    """Import the URLconf (and spaCy) up front, before Gunicorn forks.

    Without this the first request of each worker imports ``config.urls`` (which
    pulls in nltk -> tkinter, torch, KeyBERT...) in the main thread while the
    background preload imports the same libraries in another thread. Both end up
    in ``dlopen`` / ``dl_iterate_phdr`` waiting for each other and the worker never
    finishes loading (Gunicorn kills it after the 300 s timeout). Importing here,
    in the master, means workers share the modules and no thread imports
    concurrently.
    """
    from django.conf import settings

    try:
        importlib.import_module(settings.ROOT_URLCONF)
        importlib.import_module("spacy")
    except Exception:
        logger.exception("No se pudieron importar los módulos pesados al arrancar")


def preload_models_in_background() -> threading.Thread | None:
    """Start :func:`preload_models` in a daemon thread. Returns it (or None)."""
    if not preload_enabled():
        logger.info("Precarga de modelos desactivada (SEARCH_PRELOAD_MODELS)")
        return None

    thread = threading.Thread(target=preload_models, name="model-preload", daemon=True)
    thread.start()
    return thread
