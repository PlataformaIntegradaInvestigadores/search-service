import pickle
from string import punctuation

import nltk
import numpy as np
import pandas as pd
import spacy
from keybert import KeyBERT
from nltk.corpus import stopwords
from sklearn.feature_extraction.text import TfidfVectorizer
from unidecode import unidecode

from apps.search_engine.application.utils.query_translation import (
    get_query_translator,
)

nltk.download("stopwords")


class Model:
    tokenizer = TfidfVectorizer().build_tokenizer()
    stop_words = [unidecode(stopW) for stopW in stopwords.words("english")]
    non_words = list(punctuation) + ["¿", "¡", "...", ".."]
    stop_words += non_words

    _nlp = None
    _kw_model = None
    # Loaded pickles by path. The article index is ~50 MB and was read from disk
    # on every request; it only changes when the image is rebuilt.
    _models: dict = {}

    @classmethod
    def get_nlp(cls):
        if cls._nlp is None:
            cls._nlp = spacy.load("en_core_web_sm")
        return cls._nlp

    @classmethod
    def get_kw_model(cls):
        if cls._kw_model is None:
            cls._kw_model = KeyBERT()
        return cls._kw_model

    def __init__(self, type):
        self.type = type
        self.base_path = "resources/"
        self.model = self.load_model(type)
        self.nlp = self.get_nlp()
        self.kw_model = self.get_kw_model()
        self.translator = get_query_translator()

    def load_model(self, model_type: str):
        try:
            if not isinstance(model_type, str):
                raise ValueError("Type must be a string")

            root = self.base_path
            path = (
                root + "models/tf-idf/model-v10.0.pkl"
                if model_type in ["author", "article"]
                else root + "models/model-v11.0.pkl"
            )

            if path not in Model._models:
                with open(path, "rb") as fp:
                    Model._models[path] = pickle.load(fp)
            return Model._models[path]

        except Exception as e:
            raise Exception(f"Error while loading model: {str(e)}") from e

    def detect_language(self, text):
        return self.translator.detect_language(text)

    def clean_text(self, text):
        text = unidecode(text.lower())
        return "".join(
            [char if char.isalnum() or char.isspace() else " " for char in text]
        ).strip()

    def enhance_query_semantically(self, query):
        if len(query.split()) <= 3:
            return query

        keywords = self.kw_model.extract_keywords(
            query, keyphrase_ngram_range=(1, 2), stop_words="english", top_n=5
        )
        doc = self.nlp(query)
        important_words = [
            token.text
            for token in doc
            if token.is_alpha and token.text.lower() not in self.stop_words
        ]
        enhanced_query = " ".join(set(important_words + [kw[0] for kw in keywords]))
        return enhanced_query

    def process_query(self, query):
        lang = self.detect_language(query)
        if lang != "en":
            query = self.translator.translate(query)
        cleaned_query = self.clean_text(query)
        enhanced_query = self.enhance_query_semantically(cleaned_query)
        return enhanced_query

    def preprocess_topic(self, topic):
        topic = self.process_query(topic)
        tokens = self.tokenizer(topic)
        return [
            word for word in tokens if word not in self.stop_words and len(word) > 2
        ]

    def get_most_relevant_docs_by_topic_v2(self, topic, author_size):
        preprocessed_topic = self.preprocess_topic(topic)
        valid_tokens = [
            token for token in preprocessed_topic if token in self.model["vocabulary"]
        ]

        if not valid_tokens:
            return pd.Series()

        # Sum the columns of the distinct query tokens over every document, divided
        # by the token count with repetitions, as the former per-column DataFrame
        # did; slicing the sparse matrix avoids densifying one column per token.
        token_ids = list(
            dict.fromkeys(self.model["vocabulary"][token] for token in valid_tokens)
        )
        column_sums = np.asarray(self.model["matrix"][:, token_ids].sum(axis=1)).ravel()
        scores = pd.Series(column_sums / len(valid_tokens), index=self.model["indexes"])
        return (
            scores.sort_values(ascending=False).head(author_size)
            if author_size
            else scores.sort_values(ascending=False)
        )
