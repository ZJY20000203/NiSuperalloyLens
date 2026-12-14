"""Boolean query translation per source."""
from unittest import TestCase

from src.collection.query import QuerySyntaxError, translate

QUERY = '("Ni-based superalloy*" OR "Inconel 718") AND NOT review'


class QueryTranslationTests(TestCase):
    def test_scopus_searches_the_whole_expression_in_title_abstract_keywords(self):
        self.assertEqual(translate(QUERY, 'scopus').native,
                         'TITLE-ABS-KEY(("Ni-based superalloy*" OR "Inconel 718") AND NOT review)')

    def test_springer_drops_not_with_a_warning(self):
        result = translate(QUERY, 'springer')
        self.assertEqual(result.native, '"Ni-based superalloy*" OR "Inconel 718"')
        self.assertEqual(len(result.warnings), 1)

    def test_arxiv_prefixes_each_term(self):
        self.assertEqual(translate(QUERY, 'arxiv').native,
                         '(all:"Ni-based superalloy*" OR all:"Inconel 718") AND NOT all:review')

    def test_invalid_query_is_rejected(self):
        with self.assertRaises(QuerySyntaxError):
            translate('(nickel', 'scopus')
