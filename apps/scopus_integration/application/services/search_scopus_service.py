import os

from dotenv import load_dotenv

from common.custom_request import CustomRequest

load_dotenv()

# Elsevier answers in about a second; the admin dashboard must not hang on it.
SCOPUS_TIMEOUT_SECONDS = 15


class ScopusUnavailableError(Exception):
    """Scopus could not give a total. ``reason`` is safe to show to an admin."""

    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        super().__init__(
            f"Error getting total articles from Scopus: {detail or reason}"
        )


class RetrieveScopusData:
    BASE_URL = "https://api.elsevier.com/content/search/scopus"
    HEADERS = {
        "Accept": "application/json",
        "X-ELS-APIKey": os.environ.get("X_ELS_APIKEY"),
        "X-ELS-Insttoken": os.environ.get("X_ELS_INSTTOKEN"),
    }

    def __init__(self):
        self.custom_request = CustomRequest(
            self.BASE_URL, self.HEADERS, timeout=SCOPUS_TIMEOUT_SECONDS
        )

    def retrieve_data(self) -> dict:
        endpoint = ""
        params = {
            "query": "AFFIL(AFFILCOUNTRY(Ecuador))",
            "count": 25,
            "view": "COMPLETE",
            "field": "dc:identifier,doi,dc:title,coverDate,dc:description,"
            "authkeywords,afid,affilname,"
            "affiliation-city,affiliation-country,authid,authname,given-name,surname,initials",
            "cursor": "*",
        }
        return self.custom_request.do_get(endpoint, params)

    def get_total_articles_from_scopus(self) -> int:
        # Without a key Elsevier only answers 401; say so instead of calling it.
        if not self.HEADERS.get("X-ELS-APIKey"):
            raise ScopusUnavailableError("missing_api_key", "X_ELS_APIKEY is not set")
        try:
            response = self.retrieve_data()
        except Exception as e:
            raise ScopusUnavailableError("request_failed", str(e)) from e
        try:
            return int(response["search-results"]["opensearch:totalResults"])
        except (KeyError, TypeError, ValueError) as e:
            raise ScopusUnavailableError("invalid_response", repr(e)) from e
