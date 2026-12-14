from unittest import TestCase, mock

from src.collection.providers import elsevier_scopus as scopus


EID = "2-s2.0-85123456789"


def reply(core=None, **details):
    response = mock.Mock(status_code=200)
    response.json.return_value = {"abstracts-retrieval-response": {"coredata": core, **details}}
    return response


class ScopusEnrichmentTests(TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(scopus, "ELSEVIER_API_KEY", "mock-key"))
        self.get = self.enterContext(mock.patch.object(scopus.requests, "get"))
        self.session = self.enterContext(mock.patch.object(scopus.requests, "Session"))

    def test_eid_fills_gaps_with_real_article_links(self):
        self.get.return_value = reply({
            "eid": EID,
            "dc:title": " Retrieved title ",
            "dc:description": " Retrieved abstract ",
            "prism:doi": "https://doi.org/10.1234/Article.1",
            "prism:publicationName": "Known Journal",
            "prism:coverDate": "2022-09-20",
            "link": [
                {"@rel": "self", "@href": "https://api.elsevier.com/content/abstract/eid/" + EID},
                {"@rel": "publisher", "@href": "https://www.scopus.com/record/display.uri"},
                {"@ref": "pdf", "@href": "https://api.elsevier.com/content/article/pii/S0000"},
                {"@ref": "pdf", "@href": "https://publisher.test/paper.pdf?api%5Fkey=secret"},
                {"@rel": "publisher", "@href": "https://publisher.test/paper"},
                {"@ref": "full-text-pdf", "@href": "https://publisher.test/paper.pdf"},
            ],
        })
        row = {"eid": f" {EID} ", "title": " ", "doi": "not a DOI", "authors": ["Existing"],
               "year": 2022, "url": "https://www.scopus.com/record/display.uri"}
        result = scopus.enrich_by_eid(row)
        self.assertIs(result, row)
        self.assertEqual(result, {
            "eid": f" {EID} ", "title": "Retrieved title", "abstract": "Retrieved abstract",
            "doi": "10.1234/article.1", "authors": ["Existing"], "year": 2022,
            "journal": "Known Journal", "publication_date": "2022-09-20",
            "url": "https://publisher.test/paper", "pdf_url": "https://publisher.test/paper.pdf",
        })
        self.get.assert_called_once_with(
            "https://api.elsevier.com/content/abstract/eid/" + EID,
            headers={"X-ELS-APIKey": "mock-key", "Accept": "application/json"},
            timeout=20.0,
            allow_redirects=False,
        )
        self.session.assert_not_called()

    def test_preserves_populated_fields_and_reads_structured_abstract(self):
        self.get.return_value = reply(
            {"dc:title": "Different title", "prism:doi": "10.1234/SAME",
             "link": {"@rel": "scidir", "@href": "https://new.test/paper"}},
            item={"bibrecord": {"head": {"abstracts": {"abstract": {"ce:para": [
                {"$": "First paragraph."}, {"$": "Second paragraph."},
            ]}}}}},
        )
        row = {"eid": EID, "title": "Original title", "doi": "https://doi.org/10.1234/same",
               "url": "https://existing.test/paper", "extra": {"preserve": True}}
        expected = {**row, "abstract": "First paragraph.\nSecond paragraph."}
        self.assertEqual(scopus.enrich_by_eid(row), expected)

    def test_does_not_insert_bad_doi_or_metadata_urls(self):
        self.get.return_value = reply({
            "prism:doi": "missing",
            "link": [
                {"@rel": "self", "@href": "https://publisher.test/metadata", "@type": "application/pdf"},
                {"@rel": "pdf", "@href": "https://www.scopus.com/record/display.uri"},
                {"@rel": "publisher", "@href": "https://doi.org/10.1234/only-a-resolver"},
            ],
        })
        self.assertEqual(scopus.enrich_by_eid({"eid": EID}), {"eid": EID})

    def test_fills_missing_year_only_from_a_valid_cover_date(self):
        self.get.return_value = reply({"prism:coverDate": "2024-02-29"})
        self.assertEqual(scopus.enrich_by_eid({"eid": EID, "year": " "}),
                         {"eid": EID, "year": "2024", "publication_date": "2024-02-29"})
        self.get.return_value = reply({"prism:coverDate": "2023-02-29"})
        self.assertEqual(scopus.enrich_by_eid({"eid": EID}), {"eid": EID})

    def test_no_request_without_usable_eid_or_credentials(self):
        for value in (None, "", "SCOPUS_ID:85123456789", "2-s2.0-12/34", 85123456789):
            with self.subTest(eid=value):
                row = {"eid": value, "doi": "10.1234/example"}
                self.assertIs(scopus.enrich_by_eid(row), row)
        with mock.patch.object(scopus, "ELSEVIER_API_KEY", ""):
            self.assertEqual(scopus.enrich_by_eid({"eid": EID}), {"eid": EID})
        self.get.assert_not_called()
        self.session.assert_not_called()

    def test_conflicting_identifiers_do_not_enrich(self):
        row = {"eid": EID, "doi": "10.1234/original"}
        for mismatch in ({"prism:doi": "10.1234/other"}, {"eid": "2-s2.0-999"}):
            with self.subTest(mismatch=mismatch):
                self.get.reset_mock()
                self.get.return_value = reply({"dc:title": "Do not use", **mismatch})
                self.assertEqual(scopus.enrich_by_eid(dict(row)), row)
                self.get.assert_called_once()

    def test_failed_requests_are_unchanged_and_never_retried(self):
        bad_json = mock.Mock(status_code=200)
        bad_json.json.side_effect = ValueError("not JSON")
        for response in (mock.Mock(status_code=302), mock.Mock(status_code=403),
                         mock.Mock(status_code=429), bad_json, reply(["unexpected coredata"]),
                         scopus.requests.Timeout("timed out")):
            with self.subTest(response=response):
                self.get.reset_mock(side_effect=True)
                if isinstance(response, Exception):
                    self.get.side_effect = response
                else:
                    self.get.return_value = response
                row = {"eid": EID, "title": "Original"}
                self.assertEqual(scopus.enrich_by_eid(dict(row)), row)
                self.get.assert_called_once()
        self.session.assert_not_called()

    def test_doi_only_fallback_is_still_available(self):
        session = mock.Mock()
        session.get.return_value = reply({"dc:description": "DOI lookup abstract"})
        row = {"doi": "10.1234/article"}
        self.assertEqual(scopus.fill_abstract(row, session=session)["abstract"], "DOI lookup abstract")
        session.get.assert_called_once_with(
            "https://api.elsevier.com/content/abstract/doi/10.1234/article",
            headers={"X-ELS-APIKey": "mock-key", "Accept": "application/json"},
            timeout=20.0,
        )
