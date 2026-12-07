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

    # pylint: disable=protected-access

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
        request = self.factory.post('/course_discovery/', {'search_string': 'python course'})
        request.user = AnonymousUser()
        with patch('search.views.course_discovery_search', return_value={'total': 0, 'results': []}) as mock_search:
            response = views.course_discovery(request)

        self.assertEqual(response.status_code, 200)
        call_kwargs = mock_search.call_args.kwargs
        self.assertEqual(call_kwargs['search_terms'], {'python', 'course'})
        self.assertIs(call_kwargs['user'], request.user)
        self.assertTrue(call_kwargs['allow_enrollment_end_filter'])
        self.assertIsNone(call_kwargs['sort_type'])

    def test_course_discovery_filters_pagination_non_started_and_logging(self):
        request = self.factory.post(
            '/course_discovery/',
            {
                'search_string': 'python data',
                'page_size': '2',
                'page_index': '1',
                'sort_type': 'start_date',
                'languages[]': ['en', 'fr'],
                'org[]': ['OrgA'],
                'vendor': 'Acme|Beta',
                'course_category': 'AI,Data',
            },
        )
        request.user = AnonymousUser()
        raw_results = {
            'took': 3,
            'total': 3,
            'max_score': 1.0,
            'results': [
                {'data': {'id': 'c-past', 'start': '2020-01-01T00:00:00Z'}},
                {'data': {'id': 'c-future', 'start': '2099-01-01T00:00:00Z'}},
                {'data': {'id': 'c-null', 'start': 'is_null'}},
            ],
        }
        allowed_fields = ['languages', 'org', 'vendor', 'course_category']
        with patch('search.views.course_discovery_filter_fields', return_value=allowed_fields), \
                patch('search.views.is_vulnerable_text', return_value=False), \
                patch('search.views.catalog_search_log') as mock_catalog_log, \
                patch('search.views.course_discovery_search', return_value=raw_results) as mock_search:
            response = views.course_discovery(request)

        self.assertEqual(response.status_code, 200)
        call_kwargs = mock_search.call_args.kwargs
        self.assertEqual(call_kwargs['search_terms'], {'python', 'data'})
        self.assertEqual(call_kwargs['size'], 2)
        self.assertEqual(call_kwargs['from_'], 2)
        self.assertTrue(call_kwargs['allow_enrollment_end_filter'])
        self.assertEqual(call_kwargs['sort_type'], 'start_date')
        self.assertEqual(
            call_kwargs['field_dictionary'],
            {
                'languages': ['en', 'fr'],
                'org': 'OrgA',
                'vendor': ['Acme', 'Beta'],
                'course_category': ['AI', 'Data'],
            },
        )

        payload = json.loads(response.content)
        self.assertEqual(payload['page_index'], 1)
        self.assertEqual(payload['total_pages'], 2)
        self.assertFalse(payload['results'][0]['data']['non_started'])
        self.assertTrue(payload['results'][1]['data']['non_started'])
        self.assertTrue(payload['results'][2]['data']['non_started'])
        mock_catalog_log.assert_called_once()
        self.assertEqual(mock_catalog_log.call_args.args[1], 'courses')

    def test_course_discovery_rejects_vulnerable_text_and_query_parse_error(self):
        request = self.factory.post('/course_discovery/', {'search_string': '<script>'})
        request.user = AnonymousUser()
        with patch('search.views.is_vulnerable_text', return_value=True), \
                patch('search.views.course_discovery_search') as mock_search:
            response = views.course_discovery(request)

        self.assertEqual(response.status_code, 500)
        payload = json.loads(response.content)
        self.assertIn('illegal_search_string', payload)
        mock_search.assert_not_called()

        request = self.factory.post('/course_discovery/', {'search_string': '"unmatched'})
        request.user = AnonymousUser()
        with patch('search.views.is_vulnerable_text', return_value=False), \
                patch('search.views.course_discovery_search', side_effect=QueryParseError('bad query')):
            response = views.course_discovery(request)

        self.assertEqual(response.status_code, 500)
        payload = json.loads(response.content)
        self.assertEqual(payload, {'error': 'Your query seems malformed. Check for unmatched quotes.'})

    def test_discovery_views_fail_closed_when_text_validator_is_unavailable(self):
        cases = (
            (views.course_discovery, '/course_discovery/', 'course_discovery_search'),
            (views.program_discovery, '/program_discovery/', 'programs_discovery_search'),
            (views.mixed_content_discovery, '/mixed_content_discovery/', 'mixed_content_discovery_search'),
        )
        for view, path, search_name in cases:
            with self.subTest(view=view.__name__):
                request = self.factory.post(path, {'search_string': 'python'})
                request.user = AnonymousUser()
                with override_settings(EDX_SEARCH_ALLOW_UNVALIDATED_TEXT=False), \
                        patch('search.views.is_vulnerable_text', None), \
                        patch('search.views.' + search_name) as mock_search:
                    response = view(request)

                self.assertEqual(response.status_code, 500)
                self.assertIn('error', json.loads(response.content))
                mock_search.assert_not_called()

    def test_discovery_views_skip_validation_only_in_explicit_standalone_mode(self):
        request = self.factory.post('/course_discovery/', {'search_string': 'python'})
        request.user = AnonymousUser()
        with override_settings(EDX_SEARCH_ALLOW_UNVALIDATED_TEXT=True), \
                patch('search.views.is_vulnerable_text', None), \
                patch('search.views.catalog_search_log', None), \
                patch('search.views.course_discovery_filter_fields', return_value=[]), \
                patch('search.views.course_discovery_search',
                      return_value={'took': 1, 'total': 0, 'max_score': 0, 'results': []}) as mock_search:
            response = views.course_discovery(request)

        self.assertEqual(response.status_code, 200)
        mock_search.assert_called_once()

    def test_optional_platform_import_logs_warning_when_helper_is_missing(self):
        with self.assertLogs('search.views', level='WARNING') as logs:
            missing = views._optional_platform_import(  # pylint: disable=protected-access
                'util.string_utils_missing', 'is_vulnerable_text'
            )
        self.assertIsNone(missing)
        self.assertIn('util.string_utils_missing.is_vulnerable_text', logs.output[0])

    def test_course_list_search_preserves_upstream_multivalue_behavior(self):
        request = self.factory.post('/unstable/v0/course_list_search/', {'search_string': 'python course'})
        request.user = AnonymousUser()
        with patch('search.views.course_discovery_search', return_value={'total': 0, 'results': []}) as mock_search:
            response = views.course_list_search(request)

        self.assertEqual(response.status_code, 200)
        call_kwargs = mock_search.call_args.kwargs
        self.assertEqual(call_kwargs['search_terms'], ['python course'])
        self.assertTrue(call_kwargs['is_multivalue'])

    def test_do_search_adds_pagination_fields_and_handles_query_parse_error(self):
        request = self.factory.post('/', {'search_string': 'python', 'page_size': '5', 'page_index': '2'})
        request.user = AnonymousUser()
        with patch('search.views.SearchInitializer.set_search_enviroment'), \
                patch('search.views.perform_search', return_value={'total': 12, 'results': []}):
            response = views.do_search(request)

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertEqual(payload['page_index'], 2)
        self.assertEqual(payload['total_pages'], 3)

        bad_request = self.factory.post('/', {'search_string': '"unmatched'})
        bad_request.user = AnonymousUser()
        with patch('search.views.SearchInitializer.set_search_enviroment'), \
                patch('search.views.perform_search', side_effect=QueryParseError('bad query')):
            bad_response = views.do_search(bad_request)

        self.assertEqual(bad_response.status_code, 500)
        self.assertEqual(
            json.loads(bad_response.content),
            {'error': 'Your query seems malformed. Check for unmatched quotes.'},
        )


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
        # pylint: disable=protected-access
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
        archived_filters = ({'exclude': 'archived'}, {}, {})
        with patch('search.api.SearchEngine.get_search_engine', return_value=engine), \
                patch.object(SearchFilterGenerator, 'generate_field_filters', return_value=({}, {}, {})), \
                patch.object(SearchFilterGenerator, 'generate_targeting_gate', return_value=None), \
                patch.object(ProgramSearchFilterGenerator, 'generate_field_filters', return_value=archived_filters), \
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
        archived_filters = ({'exclude': 'archived'}, {}, {})
        with patch('search.api.SearchEngine.get_search_engine', return_value=engine), \
                patch.object(ProgramSearchFilterGenerator, 'generate_field_filters', return_value=archived_filters), \
                patch.object(ProgramSearchFilterGenerator, 'generate_targeting_gate', return_value=None):
            programs_discovery_search(only_released_courses=False)

        additional = engine.search.call_args.kwargs['additional_filters']
        self.assertEqual(len(additional), 1)
        self.assertIn('bool', additional[0])


class GaTotalDocCountTests(SimpleTestCase):
    """Tests for LT ga_total doc_count scoping in ElasticSearchEngine.search."""

    # pylint: disable=protected-access

    def _make_engine(self, search_response):
        """Construct an ElasticSearchEngine with a mocked Elasticsearch client."""
        engine = ElasticSearchEngine.__new__(ElasticSearchEngine)
        engine._index_name = 'courseware_index'
        engine._es = Mock()
        engine._es.search.return_value = search_response
        return engine

    def test_ga_total_high_privilege_keeps_org_and_doc_type_without_user_facets(self):
        engine = self._make_engine({
            'took': 2,
            'hits': {'max_score': None, 'total': {'value': 3}, 'hits': []},
            'aggregations': {
                'total_records': {'doc_count': 100, 'authorized': {'doc_count': 42}},
            },
        })

        result = engine.search(
            field_dictionary={
                'org': 'OrgA',
                'languages': 'en',
                'vendor': 'Acme',
                'course_category': 'AI',
                'enrollment_start': {'gte': '2026-01-01'},
            },
            doc_type='course_info',
            targeting_gate={'flag_field': 'is_private', 'key_field': 'course', 'allowed': ['c1']},
            ga_total=True,
        )

        self.assertEqual(result['total'], 3)
        self.assertEqual(result['doc_count'], 42)
        body = engine._es.search.call_args.kwargs['body']
        auth_filter = body['aggs']['total_records']['aggs']['authorized']['filter']['bool']['filter']
        self.assertIn({'term': {TYPE: 'course_info'}}, auth_filter)
        self.assertIn({'term': {'org': 'OrgA'}}, auth_filter)
        serialized = json.dumps(auth_filter)
        for excluded_field in ('languages', 'vendor', 'course_category', 'enrollment_start', 'is_private'):
            self.assertNotIn(excluded_field, serialized)

    def test_ga_total_high_privilege_without_org_uses_doc_type_or_match_all(self):
        engine = self._make_engine({
            'took': 1,
            'hits': {'max_score': None, 'total': {'value': 1}, 'hits': []},
            'aggregations': {
                'total_records': {'doc_count': 5, 'authorized': {'doc_count': 5}},
            },
        })

        engine.search(field_dictionary={'languages': 'en'}, doc_type='course_info', ga_total=True)
        body = engine._es.search.call_args.kwargs['body']
        auth_filter = body['aggs']['total_records']['aggs']['authorized']['filter']
        self.assertEqual(auth_filter['bool']['filter'], [{'term': {TYPE: 'course_info'}}])

        engine.search(field_dictionary={'languages': 'en'}, ga_total=True)
        body_no_type = engine._es.search.call_args.kwargs['body']
        self.assertEqual(
            body_no_type['aggs']['total_records']['aggs']['authorized']['filter'],
            {'match_all': {}},
        )

    def test_ga_total_low_privilege_returns_authorized_course_or_uuid_count(self):
        engine = self._make_engine({
            'took': 1,
            'hits': {'max_score': None, 'total': {'value': 1}, 'hits': []},
        })

        res_list = engine.search(
            field_dictionary={'org': 'OrgA', 'course': ['c1', 'c2'], 'languages': 'en'},
            doc_type='course_info',
            ga_total=True,
        )
        self.assertEqual(res_list['doc_count'], 2)
        self.assertNotIn('aggs', engine._es.search.call_args.kwargs['body'])

        res_scalar = engine.search(
            field_dictionary={'course': 'c1', 'languages': 'en'},
            doc_type='course_info',
            ga_total=True,
        )
        self.assertEqual(res_scalar['doc_count'], 1)

        res_empty = engine.search(field_dictionary={'course': []}, ga_total=True)
        self.assertEqual(res_empty['doc_count'], 0)

        res_uuid = engine.search(
            field_dictionary={'uuid': ['p1', 'p2', 'p3'], 'languages': 'fr'},
            ga_total=True,
        )
        self.assertEqual(res_uuid['doc_count'], 3)

        res_uuid_scalar = engine.search(field_dictionary={'uuid': 'p1'}, ga_total=True)
        self.assertEqual(res_uuid_scalar['doc_count'], 1)
