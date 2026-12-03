"""Tests for LT discovery routes, ES 7/8 mixed search, and program archived filter."""

from datetime import datetime
import json
from unittest.mock import Mock, patch

from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import resolve
from elasticsearch import exceptions
from pytz import UTC

from search import views
from search.api import (
    QueryParseError,
    mixed_content_discovery_search,
    program_not_archived_filter,
    programs_discovery_search,
)
from search.elastic import TYPE, ElasticSearchEngine, _sort_fields, search_mixed_discovery
from search.filter_generator import SearchFilterGenerator
from search.program_filter_generator import SearchFilterGenerator as ProgramSearchFilterGenerator


class DiscoveryUrlResolutionTests(SimpleTestCase):
    """Ensure LT discovery routes are mounted alongside upstream URLs (DEF-13)."""

    def test_program_and_mixed_discovery_urls_resolve(self):
        self.assertEqual(resolve('/program_discovery/').view_name, 'program_discovery')
        self.assertEqual(resolve('/mixed_content_discovery/').view_name, 'mixed_content_discovery')
        self.assertEqual(resolve('/course_discovery/').view_name, 'course_discovery')


class DiscoveryViewHelpersTests(SimpleTestCase):
    """Tests for mixed/program discovery helpers in search.views."""

    def test_total_pages(self):
        self.assertEqual(views._total_pages(0, 20), 0)
        self.assertEqual(views._total_pages(20, 20), 1)
        self.assertEqual(views._total_pages(21, 20), 2)
        self.assertEqual(views._total_pages(10, 0), 0)

    @override_settings(
        ELASTIC_SEARCH_INDEX_PREFIX='',
        COURSEWARE_INDEX_NAME='courseware_index',
        PROGRAM_INDEX_NAME='program_index',
    )
    def test_content_type_for_mixed_hit_without_prefix(self):
        self.assertEqual(views._content_type_for_mixed_hit({'_index': 'courseware_index'}), 'course')
        self.assertEqual(views._content_type_for_mixed_hit({'_index': 'program_index_20261203'}), 'program')
        self.assertEqual(views._content_type_for_mixed_hit({'_index': 'other_index'}), 'unknown')

    @override_settings(
        ELASTIC_SEARCH_INDEX_PREFIX='merge313a_es',
        COURSEWARE_INDEX_NAME='courseware_index',
        PROGRAM_INDEX_NAME='program_index',
    )
    def test_content_type_for_mixed_hit_strips_index_prefix(self):
        self.assertEqual(
            views._content_type_for_mixed_hit({'_index': 'merge313a_escourseware_index'}),
            'course',
        )
        self.assertEqual(
            views._content_type_for_mixed_hit({'_index': 'merge313a_esprogram_index_20261203'}),
            'program',
        )

    def test_parse_start_date(self):
        self.assertIsNone(views._parse_start_date(None))
        self.assertIsNone(views._parse_start_date(''))
        self.assertIsNone(views._parse_start_date('is_null'))
        self.assertEqual(
            views._parse_start_date('2026-01-02T03:04:05Z'),
            datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
        )
        self.assertEqual(
            views._parse_start_date('2026-01-02T03:04:05+00:00'),
            datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
        )
        self.assertEqual(
            views._parse_start_date('2026-01-02T03:04:05.123456Z'),
            datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC),
        )


class DiscoveryViewsTests(TestCase):
    """Tests for HTTP views in search.views."""

    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()
        track_patcher = patch('search.views.track')
        self.addCleanup(track_patcher.stop)
        track_patcher.start()

    @override_settings(
        ELASTIC_SEARCH_INDEX_PREFIX='merge313a_es',
        COURSEWARE_INDEX_NAME='courseware_index',
        PROGRAM_INDEX_NAME='program_index',
    )
    def test_mixed_content_discovery_returns_200_with_classified_hits(self):
        request = self.factory.post('/mixed_content_discovery/', {'search_string': 'python', 'page_size': '10'})
        request.user = AnonymousUser()
        raw_results = {
            'took': 4,
            'total': 2,
            'max_score': 1.5,
            'results': [
                {
                    '_index': 'merge313a_escourseware_index',
                    'data': {'id': 'course-v1:A+B+C', 'start': '2020-01-01T00:00:00+00:00'},
                },
                {
                    '_index': 'merge313a_esprogram_index_20261203',
                    'data': {'uuid': 'prog-1', 'start': 'is_null'},
                },
            ],
            'facets': {'languages': {'terms': {'en': 2}, 'total': 2, 'other': 0, 'missing': 0}},
        }
        with patch('search.views.mixed_content_discovery_search', return_value=raw_results):
            response = views.mixed_content_discovery(request)

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertEqual(payload['total'], 2)
        self.assertEqual(payload['total_pages'], 1)
        self.assertEqual(payload['results'][0]['content_type'], 'course')
        self.assertFalse(payload['results'][0]['data']['non_started'])
        self.assertEqual(payload['results'][1]['content_type'], 'program')
        self.assertTrue(payload['results'][1]['data']['non_started'])

    def test_program_discovery_exception_logging_does_not_fail(self):
        request = self.factory.post('/program_discovery/', {'search_string': 'python'})
        request.user = AnonymousUser()
        with patch('search.views.programs_discovery_search', side_effect=RuntimeError('boom')), \
                patch('search.views.log') as mock_log:
            response = views.program_discovery(request)

        self.assertEqual(response.status_code, 500)
        payload = json.loads(response.content)
        self.assertEqual(payload['error_description'], 'boom')
        self.assertTrue(mock_log.exception.called)

    def test_course_discovery_forwards_search_terms_and_user(self):
        request = self.factory.post('/course_discovery/', {'search_string': 'python'})
        request.user = AnonymousUser()
        with patch('search.views.course_discovery_search', return_value={'total': 0, 'results': []}) as mock_search:
            response = views.course_discovery(request)

        self.assertEqual(response.status_code, 200)
        call_kwargs = mock_search.call_args.kwargs
        self.assertEqual(call_kwargs['search_terms'], ['python'])
        self.assertIs(call_kwargs['user'], request.user)


class MixedDiscoveryAndArchivedFilterTests(SimpleTestCase):
    """Tests for ES 7/8 query building, PR #47 filter, and mixed discovery transport."""

    def test_program_not_archived_filter_uses_es7_bool_without_end_term(self):
        clause = program_not_archived_filter(now=datetime(2026, 12, 3, 12, 0, 0))
        self.assertIn('bool', clause)
        should = clause['bool']['should']
        self.assertNotIn('or', clause)
        self.assertNotIn({'term': {'end': 'is_null'}}, should)
        self.assertIn({'term': {'released_date': 'is_null'}}, should)
        self.assertIn({'bool': {'must_not': [{'exists': {'field': 'end'}}]}}, should)
        self.assertIn({'range': {'end': {'gte': '2026-12-03T12:00:00'}}}, should)

    def test_sort_fields_preserves_date_and_boolean_unmapped_types(self):
        sort = _sort_fields([
            {'start': {'order': 'desc', 'ignore_unmapped': True, 'unmapped_type': 'string'}},
            {'new_course_flag': {'order': 'desc', 'ignore_unmapped': True, 'unmapped_type': 'string'}},
            {'new_flag_expired_date': {'order': 'desc', 'ignore_unmapped': True, 'unmapped_type': 'string'}},
            {'raw_display_name': {'order': 'asc', 'ignore_unmapped': True, 'unmapped_type': 'string'}},
        ])
        self.assertEqual(sort, [
            {'start': {'order': 'desc', 'unmapped_type': 'date'}},
            {'new_course_flag': {'order': 'desc', 'unmapped_type': 'boolean'}},
            {'new_flag_expired_date': {'order': 'desc', 'unmapped_type': 'date'}},
            {'raw_display_name': {'order': 'asc', 'unmapped_type': 'keyword'}},
        ])

    @override_settings(ELASTIC_SEARCH_INDEX_PREFIX='test_es')
    def test_search_mixed_discovery_ignores_unavailable_and_wraps_parse_error(self):
        engine = Mock(spec=ElasticSearchEngine)
        engine._es = Mock()
        engine._es.search.return_value = {
            'took': 1,
            'hits': {'max_score': None, 'total': {'value': 0}, 'hits': []},
        }
        scoped = [('courseware_index', {'match_all': {}}), ('program_index', {'match_all': {}})]
        search_mixed_discovery(engine, scoped, sort=[], size=10, from_=0)
        self.assertTrue(engine._es.search.call_args.kwargs['ignore_unavailable'])

        engine._es.search.side_effect = exceptions.RequestError(400, 'parsing_exception', {})
        with self.assertRaises(QueryParseError):
            search_mixed_discovery(engine, scoped, sort=[], size=10, from_=0)

    def test_mixed_content_discovery_search_filters_course_info_and_archived_programs(self):
        engine = Mock(spec=ElasticSearchEngine)
        with patch('search.api.SearchEngine.get_search_engine', return_value=engine), \
                patch.object(SearchFilterGenerator, 'generate_field_filters', return_value=({}, {}, {})), \
                patch.object(SearchFilterGenerator, 'generate_targeting_gate', return_value=None), \
                patch.object(
                    ProgramSearchFilterGenerator,
                    'generate_field_filters',
                    return_value=({'exclude': 'archived'}, {}, {}),
                ), \
                patch.object(ProgramSearchFilterGenerator, 'generate_targeting_gate', return_value=None), \
                patch('search.elastic.search_mixed_discovery', return_value={'results': [], 'total': 0}) as mock_mixed:
            mixed_content_discovery_search()

        scoped_queries = dict(mock_mixed.call_args.args[1])
        course_filters = scoped_queries['courseware_index']['bool']['filter']
        program_filters = scoped_queries['program_index']['bool']['filter']
        self.assertIn({'term': {TYPE: 'course_info'}}, course_filters)
        self.assertTrue(any('bool' in f and 'should' in f['bool'] for f in program_filters))

    def test_programs_discovery_search_passes_additional_filters_for_archived(self):
        engine = Mock()
        engine.search.return_value = {'results': [], 'total': 0}
        with patch('search.api.SearchEngine.get_search_engine', return_value=engine), \
                patch.object(
                    ProgramSearchFilterGenerator,
                    'generate_field_filters',
                    return_value=({'exclude': 'archived'}, {}, {}),
                ), \
                patch.object(ProgramSearchFilterGenerator, 'generate_targeting_gate', return_value=None):
            programs_discovery_search(only_released_courses=False)

        additional = engine.search.call_args.kwargs['additional_filters']
        self.assertEqual(len(additional), 1)
        self.assertIn('bool', additional[0])
