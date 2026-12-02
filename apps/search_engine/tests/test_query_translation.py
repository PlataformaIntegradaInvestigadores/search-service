"""Unitarias de QueryTranslator: deteccion de idioma, traduccion local con
terminos protegidos, cache y degradacion cuando falta el modelo.

El motor de traduccion es inyectable: aqui se usa uno falso que marca lo que
recibe, para no cargar el modelo de 80 MB. El detector es lingua real."""

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from apps.search_engine.application.utils import query_translation
from apps.search_engine.application.utils.query_translation import (
    QueryTranslator,
    _marian_engine,
    get_query_translator,
)


class FakeEngine:
    def __init__(self):
        self.calls = []

    def __call__(self, texts):
        self.calls.append(list(texts))
        return [f"<{text}>" for text in texts]


def _translator(engine=None, **kwargs):
    engine = engine or FakeEngine()
    return QueryTranslator(
        model_dir="/modelo", engine_factory=lambda _: engine, **kwargs
    )


class DetectLanguageTests(SimpleTestCase):
    def setUp(self):
        self.translator = _translator()

    def test_detecta_espanol(self):
        for text in (
            "aprendizaje automático",
            "aprendizaje automatico",
            "inteligencia artificial",
            "cambio climático",
            "biodiversidad",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.translator.detect_language(text), "es")

    def test_detecta_ingles_en_consultas_cortas(self):
        for text in (
            "machine learning",
            "artificial intelligence",
            "climate change",
            "computer vision",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.translator.detect_language(text), "en")

    def test_consulta_mixta_con_palabras_funcionales_espanolas(self):
        self.assertEqual(
            self.translator.detect_language("deep learning en salud"), "es"
        )

    def test_texto_sin_idioma_claro_cuenta_como_ingles(self):
        self.assertEqual(self.translator.detect_language("2020"), "en")

    def test_error_del_detector_cuenta_como_ingles(self):
        translator = _translator(detector_factory=MagicMock(side_effect=OSError))

        self.assertEqual(translator.detect_language("redes neuronales"), "en")


class TranslateTests(SimpleTestCase):
    def setUp(self):
        self.engine = FakeEngine()
        self.translator = _translator(self.engine)

    def test_traduce_la_consulta_completa(self):
        result = self.translator.translate("  aprendizaje automático ")

        self.assertEqual(result, "<aprendizaje automático>")
        self.assertEqual(self.engine.calls, [["aprendizaje automático"]])

    def test_texto_sin_letras_no_llama_al_modelo(self):
        self.assertEqual(self.translator.translate("2020-2023"), "2020-2023")
        self.assertEqual(self.engine.calls, [])

    def test_cachea_las_traducciones(self):
        self.translator.translate("minería de datos")
        self.translator.translate("minería de datos")

        self.assertEqual(len(self.engine.calls), 1)

    def test_error_al_traducir_devuelve_el_original_sin_cachearlo(self):
        engine = MagicMock(side_effect=[RuntimeError("boom"), ["data mining"]])
        translator = _translator(engine)

        with self.assertLogs(query_translation.logger, "ERROR"):
            self.assertEqual(
                translator.translate("minería de datos"), "minería de datos"
            )
        self.assertEqual(translator.translate("minería de datos"), "data mining")


class RestoreCodesTests(SimpleTestCase):
    """El modelo deforma algunos codigos con digitos ("COVID-19" -> "CIVID-19")."""

    def _translate(self, text, output):
        return _translator(MagicMock(return_value=[output])).translate(text)

    def test_restaura_el_codigo_deformado(self):
        result = self._translate("COVID-19 en Ecuador", "CIVID-19 in Ecuador")

        self.assertEqual(result, "COVID-19 in Ecuador")

    def test_restaura_varios_codigos_y_respeta_la_puntuacion(self):
        result = self._translate(
            "variantes H1N1 y COVID-19, en 2020",
            "H1N2 and CIVID-19, variants in 2020",
        )

        self.assertEqual(result, "H1N1 and COVID-19, variants in 2020")

    def test_codigo_intacto_no_cambia(self):
        result = self._translate("casos de COVID-19", "COVID-19 cases")

        self.assertEqual(result, "COVID-19 cases")

    def test_sin_token_parecido_deja_la_traduccion(self):
        result = self._translate("datos de 2020", "data from last year")

        self.assertEqual(result, "data from last year")

    def test_las_siglas_se_traducen(self):
        result = self._translate("informes de la ONU", "UN reports")

        self.assertEqual(result, "UN reports")


class ModelUnavailableTests(SimpleTestCase):
    def setUp(self):
        self.factory = MagicMock(side_effect=FileNotFoundError("sin modelo"))
        self.translator = QueryTranslator(
            model_dir="/no/existe", engine_factory=self.factory
        )

    def test_devuelve_el_texto_original_y_no_reintenta_cargar(self):
        with self.assertLogs(query_translation.logger, "ERROR") as logs:
            first = self.translator.translate("minería de datos")
        second = self.translator.translate("energía solar")

        self.assertEqual(first, "minería de datos")
        self.assertEqual(second, "energía solar")
        self.factory.assert_called_once_with("/no/existe")
        self.assertIn("/no/existe", logs.output[0])

    def test_warm_up_informa_que_no_esta_listo(self):
        with self.assertLogs(query_translation.logger, "ERROR"):
            self.assertFalse(self.translator.warm_up())


class WarmUpTests(SimpleTestCase):
    def test_carga_detector_y_modelo(self):
        factory = MagicMock(return_value=FakeEngine())
        translator = QueryTranslator(model_dir="/modelo", engine_factory=factory)

        self.assertTrue(translator.warm_up())
        self.assertTrue(translator.warm_up())
        factory.assert_called_once_with("/modelo")

    def test_fallo_del_detector(self):
        translator = _translator(detector_factory=MagicMock(side_effect=OSError))

        with self.assertLogs(query_translation.logger, "ERROR"):
            self.assertFalse(translator.warm_up())


class ConfigurationTests(SimpleTestCase):
    def test_directorio_del_modelo_desde_el_entorno(self):
        with patch.dict("os.environ", {"QUERY_TRANSLATION_MODEL_DIR": "/env/model"}):
            self.assertEqual(QueryTranslator().model_dir, "/env/model")

    def test_directorio_por_defecto(self):
        with patch.dict("os.environ", clear=True):
            self.assertEqual(
                QueryTranslator().model_dir, query_translation.DEFAULT_MODEL_DIR
            )

    def test_traductor_compartido_por_proceso(self):
        with patch.object(query_translation, "_shared", None):
            first = get_query_translator()
            self.assertIs(get_query_translator(), first)


class MarianEngineTests(SimpleTestCase):
    """El motor real, con CTranslate2 y el tokenizador simulados."""

    def test_traduce_por_lotes_con_el_tokenizador_marian(self):
        tokenizer = MagicMock()
        tokenizer.encode.side_effect = lambda text: [len(text)]
        tokenizer.convert_ids_to_tokens.side_effect = lambda ids: [f"tok{ids[0]}"]
        tokenizer.convert_tokens_to_ids.side_effect = lambda tokens: tokens
        tokenizer.decode.side_effect = lambda tokens, skip_special_tokens: (
            " ".join(tokens) if skip_special_tokens else None
        )
        transformers = SimpleNamespace(
            MarianTokenizer=MagicMock(from_pretrained=MagicMock(return_value=tokenizer))
        )
        translator = MagicMock()
        translator.translate_batch.return_value = [
            SimpleNamespace(hypotheses=[["data", "mining"]]),
            SimpleNamespace(hypotheses=[["solar", "energy"]]),
        ]
        ctranslate2 = SimpleNamespace(Translator=MagicMock(return_value=translator))

        with (
            patch.dict(
                sys.modules, {"ctranslate2": ctranslate2, "transformers": transformers}
            ),
            patch.dict("os.environ", {"QUERY_TRANSLATION_THREADS": "3"}),
        ):
            engine = _marian_engine("/modelo")
            result = engine(["minería de datos", "energía"])

        self.assertEqual(result, ["data mining", "solar energy"])
        ctranslate2.Translator.assert_called_once_with(
            "/modelo",
            device="cpu",
            compute_type="int8",
            inter_threads=1,
            intra_threads=3,
        )
        translator.translate_batch.assert_called_once_with(
            [["tok16"], ["tok7"]], beam_size=2, max_decoding_length=128
        )
