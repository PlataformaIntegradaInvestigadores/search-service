from typing import Any

from apps.search_engine.domain.repositories.article_repository import ArticleRepository


class MostRelevantArticlesUseCase:
    """One page of the articles most relevant to a topic.

    The TF-IDF ranking scores every document of the index (about 80k), most of
    them with relevance 0 and many no longer in Neo4j. Only the documents with a
    positive score are looked up, with a single light query for their dates; the
    full detail (authors, affiliations) is fetched for the requested page alone.
    """

    def __init__(self, article_repository: ArticleRepository):
        self.article_repository = article_repository

    def execute(
        self,
        topic: str,
        page: int,
        size: int,
        filter_years: list[str] | None = None,
        filter_type: str | None = None,
    ) -> tuple[list[dict[str, Any]], list[str], int]:
        """Return ``(page_articles, publication_dates, total)``.

        ``publication_dates`` covers every relevant article in the graph, before
        the year filter, so the frontend can offer every year as a facet.
        ``total`` counts the relevant articles left after the year filter.
        """
        results = self.article_repository.find_most_relevant_articles_by_topic(topic)
        ranked = self._relevant_only(self._normalize(results))
        if not ranked:
            return [], [], 0

        dates = self.article_repository.find_publication_dates_by_ids(
            [article["scopus_id"] for article in ranked]
        )
        existing = [article for article in ranked if article["scopus_id"] in dates]
        publication_dates = [
            dates[article["scopus_id"]]
            for article in existing
            if dates[article["scopus_id"]]
        ]

        if filter_years:
            include = (filter_type or "include") == "include"
            # An article without a date matched neither "include" nor "exclude"
            # in the former Cypher filter (CONTAINS on null), so it stays out.
            existing = [
                article
                for article in existing
                if dates[article["scopus_id"]]
                and self._matches_years(dates[article["scopus_id"]], filter_years)
                == include
            ]

        total = len(existing)
        start = (page - 1) * size
        page_ranked = existing[start : start + size]
        if not page_ranked:
            return [], publication_dates, total

        relevance_by_id = {
            article["scopus_id"]: article["relevance"] for article in page_ranked
        }
        page_articles, _ = self.article_repository.find_articles_by_ids(
            list(relevance_by_id), 1, len(relevance_by_id), order_by_date=False
        )
        for article in page_articles:
            article["relevance"] = relevance_by_id.get(str(article["scopus_id"]), 0.0)
        page_articles.sort(key=lambda article: article["relevance"], reverse=True)
        return page_articles, publication_dates, total

    @staticmethod
    def _normalize(results) -> list[dict[str, Any]]:
        """Accept both the list of dicts and the legacy pandas Series."""
        if isinstance(results, list):
            return [
                {
                    "scopus_id": str(article["scopus_id"]),
                    "relevance": float(article.get("relevance", 0.0)),
                }
                for article in results
                if isinstance(article, dict) and article.get("scopus_id") is not None
            ]
        if hasattr(results, "items"):
            return [
                {"scopus_id": str(scopus_id), "relevance": float(score)}
                for scopus_id, score in results.items()
            ]
        return []

    @staticmethod
    def _relevant_only(ranked: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Drop zero scores and repeated IDs, best score first."""
        seen: set[str] = set()
        relevant = []
        for article in sorted(ranked, key=lambda a: a["relevance"], reverse=True):
            if article["relevance"] <= 0 or article["scopus_id"] in seen:
                continue
            seen.add(article["scopus_id"])
            relevant.append(article)
        return relevant

    @staticmethod
    def _matches_years(publication_date: str, years: list[str]) -> bool:
        return any(str(year) in publication_date for year in years)
