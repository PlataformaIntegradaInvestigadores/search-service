from unittest import TestCase
from unittest.mock import Mock

import pandas as pd

from apps.search_engine.application.usecases.article.most_relevant_articles_by_topic_usecase import (  # noqa: E501
    MostRelevantArticlesUseCase,
)


def _details(ids, *_args, **_kwargs):
    # Neo4j returns the page in no particular order: reversed on purpose.
    return [{"scopus_id": i, "title": f"Title {i}"} for i in reversed(ids)], len(ids)


class MostRelevantArticlesUseCaseTest(TestCase):
    def setUp(self) -> None:
        self.repository = Mock()
        self.repository.find_articles_by_ids.side_effect = _details
        self.use_case = MostRelevantArticlesUseCase(self.repository)

    def _rank(self, scores: dict, dates: dict) -> None:
        self.repository.find_most_relevant_articles_by_topic.return_value = pd.Series(
            scores
        )
        self.repository.find_publication_dates_by_ids.return_value = dates

    def test_accepts_enriched_article_list_from_current_repository(self) -> None:
        self.repository.find_most_relevant_articles_by_topic.return_value = [
            {"scopus_id": "A-1", "relevance": 0.91, "title": "First"},
            {"scopus_id": "A-2", "relevance": 0.73, "title": "Second"},
        ]
        self.repository.find_publication_dates_by_ids.return_value = {
            "A-1": "2024-01-01",
            "A-2": "2023-01-01",
        }

        articles, dates, total = self.use_case.execute("smart grids", page=1, size=10)

        self.assertEqual([a["scopus_id"] for a in articles], ["A-1", "A-2"])
        self.assertEqual([a["relevance"] for a in articles], [0.91, 0.73])
        self.assertEqual(dates, ["2024-01-01", "2023-01-01"])
        self.assertEqual(total, 2)

    def test_drops_zero_scores_before_querying_the_graph(self) -> None:
        self._rank({"A": 0.0, "B": 0.4, "C": 0.0, "D": 0.9}, {"B": "2020", "D": "2021"})

        self.use_case.execute("t", page=1, size=10)

        self.repository.find_publication_dates_by_ids.assert_called_once_with(
            ["D", "B"]
        )

    def test_fetches_detail_for_the_requested_page_only(self) -> None:
        scores = {f"A{i}": 1.0 - i / 100 for i in range(25)}
        self._rank(scores, {k: "2022-05-01" for k in scores})

        articles, _, total = self.use_case.execute("t", page=2, size=10)

        expected = [f"A{i}" for i in range(10, 20)]
        self.assertEqual(total, 25)
        self.assertEqual([a["scopus_id"] for a in articles], expected)
        self.assertEqual(self.repository.find_articles_by_ids.call_args[0][0], expected)

    def test_ids_missing_from_the_graph_are_not_counted(self) -> None:
        self._rank({"A": 0.9, "GHOST": 0.8, "B": 0.7}, {"A": "2020", "B": "2021"})

        articles, dates, total = self.use_case.execute("t", page=1, size=10)

        self.assertEqual(total, 2)
        self.assertEqual([a["scopus_id"] for a in articles], ["A", "B"])
        self.assertEqual(dates, ["2020", "2021"])

    def test_include_year_filter_keeps_facets_of_every_year(self) -> None:
        self._rank(
            {"A": 0.9, "B": 0.8, "C": 0.7},
            {"A": "2020-01-01", "B": "2021-03-01", "C": None},
        )

        articles, dates, total = self.use_case.execute(
            "t", page=1, size=10, filter_years=["2021"], filter_type="include"
        )

        self.assertEqual([a["scopus_id"] for a in articles], ["B"])
        self.assertEqual(total, 1)
        self.assertEqual(dates, ["2020-01-01", "2021-03-01"])

    def test_exclude_year_filter_also_drops_articles_without_date(self) -> None:
        self._rank(
            {"A": 0.9, "B": 0.8, "C": 0.7},
            {"A": "2020-01-01", "B": "2021-03-01", "C": None},
        )

        articles, _, total = self.use_case.execute(
            "t", page=1, size=10, filter_years=["2021"], filter_type="exclude"
        )

        self.assertEqual([a["scopus_id"] for a in articles], ["A"])
        self.assertEqual(total, 1)

    def test_page_past_the_end_skips_the_detail_query(self) -> None:
        self._rank({"A": 0.9}, {"A": "2020"})

        result = self.use_case.execute("t", page=3, size=10)

        self.assertEqual(result, ([], ["2020"], 1))
        self.repository.find_articles_by_ids.assert_not_called()

    def test_no_relevant_documents_skips_the_graph(self) -> None:
        self._rank({"A": 0.0}, {})

        self.assertEqual(self.use_case.execute("t", page=1, size=10), ([], [], 0))
        self.repository.find_publication_dates_by_ids.assert_not_called()

    def test_empty_series_from_unknown_tokens(self) -> None:
        self.repository.find_most_relevant_articles_by_topic.return_value = pd.Series(
            dtype=float
        )

        self.assertEqual(self.use_case.execute("t", page=1, size=10), ([], [], 0))
