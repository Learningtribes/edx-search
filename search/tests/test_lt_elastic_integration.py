"""Live Elasticsearch integration tests for LT search contracts."""

import uuid
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, override_settings
from elasticsearch import Elasticsearch, exceptions

from search.api import QueryParseError
from search.elastic import TYPE, ElasticSearchEngine, build_elasticsearch_query_dict, search_mixed_discovery


class LTLiveElasticsearchIntegrationTests(TestCase):
    """Exercise LT ElasticSearchEngine and mixed discovery against real Elasticsearch."""

    def setUp(self):
        super().setUp()
        self.prefix = f"test_lt_{uuid.uuid4().hex[:12]}_"
        self.course_index = "courseware_index"
        self.program_index = "program_index"
        self.es_client = Elasticsearch(settings.ELASTIC_SEARCH_CONFIG)
        self.addCleanup(self._cleanup_indices)

    def _cleanup_indices(self):
        for name in (self.course_index, self.program_index):
            full_name = self.prefix + name
            if self.es_client.indices.exists(index=full_name):
                self.es_client.indices.delete(index=full_name)

    def test_typed_index_search_remove_facets_and_targeting(self):
        """Verify typed indexing, ga_total scoping, targeting gates, facets, and deletion."""
        with override_settings(ELASTIC_SEARCH_INDEX_PREFIX=self.prefix):
            engine = ElasticSearchEngine(index=self.course_index)
            engine.index(
                "course_info",
                [
                    {
                        "id": "course-v1:A+C1+2026",
                        "course": "course-v1:A+C1+2026",
                        "content": {"display_name": "Alpha Python", "course_id": "course-v1:A+C1+2026"},
                        "org": "OrgA",
                        "languages": ["en"],
                        "course_status": "released",
                        "discoverable_only_by_targeted": False,
                        "start": "2026-01-01T00:00:00Z",
                    },
                    {
                        "id": "course-v1:A+C2+2026",
                        "course": "course-v1:A+C2+2026",
                        "content": {"display_name": "Beta Python", "course_id": "course-v1:A+C2+2026"},
                        "org": "OrgA",
                        "languages": ["fr"],
                        "discoverable_only_by_targeted": True,
                        "start": "2026-02-01T00:00:00Z",
                    },
                ],
                refresh=True,
            )
            engine.index(
                "courseware_content",
                [
                    {
                        "id": "block-1",
                        "course": "course-v1:A+C1+2026",
                        "content": {"display_name": "Alpha Python Lesson"},
                    }
                ],
                refresh=True,
            )

            # Filter with missing_included=True keeps C2; targeting_gate excludes C2 unless allowed.
            # ga_total ignores user facets/targeting_gate while preserving lt_document_type and org.
            ungated = engine.search(
                query_strings=["Python"],
                doc_type="course_info",
                filter_dictionary={"course_status": {"value": "released", "missing_included": True}},
                targeting_gate={
                    "flag_field": "discoverable_only_by_targeted",
                    "key_field": "course",
                    "allowed": [],
                },
                facet_terms={"languages": {"size": 10}},
                ga_total=True,
                sort=[{"start": {"order": "asc"}}],
            )
            self.assertEqual([r["_id"] for r in ungated["results"]], ["course-v1:A+C1+2026"])
            self.assertEqual(ungated["facets"]["languages"]["terms"].get("en"), 1)
            self.assertEqual(ungated["doc_count"], 2)

            faceted_ga = engine.search(
                field_dictionary={"org": "OrgA", "languages": "en"},
                doc_type="course_info",
                ga_total=True,
            )
            self.assertEqual(faceted_ga["total"], 1)
            self.assertEqual(faceted_ga["doc_count"], 2)

            low_priv_ga = engine.search(
                field_dictionary={"org": "OrgA", "course": ["course-v1:A+C1+2026"], "languages": "fr"},
                doc_type="course_info",
                ga_total=True,
            )
            self.assertEqual(low_priv_ga["total"], 0)
            self.assertEqual(low_priv_ga["doc_count"], 1)

            strict = engine.search(
                query_strings=["Python"],
                doc_type="course_info",
                filter_dictionary={"course_status": {"value": "released", "missing_included": False}},
                exclude_dictionary={"org": "OrgB"},
                targeting_gate={
                    "flag_field": "discoverable_only_by_targeted",
                    "key_field": "course",
                    "allowed": ["course-v1:A+C2+2026"],
                },
            )
            self.assertEqual([r["_id"] for r in strict["results"]], ["course-v1:A+C1+2026"])

            engine.remove("course_info", ["course-v1:A+C1+2026", "missing-id"], refresh=True)
            after_remove = engine.search(query_strings=["Python"], doc_type="course_info")
            self.assertEqual([r["_id"] for r in after_remove["results"]], ["course-v1:A+C2+2026"])

            with self.assertRaises(QueryParseError):
                with patch.object(
                    engine._es,  # pylint: disable=protected-access
                    "search",
                    side_effect=exceptions.RequestError(400, "parsing_exception", {}),
                ):
                    engine.search(query_strings=["bad"])

    def test_search_mixed_discovery_across_course_and_program_indices(self):
        """Verify search_mixed_discovery returns sorted hits across course and program indices."""
        with override_settings(ELASTIC_SEARCH_INDEX_PREFIX=self.prefix):
            course_engine = ElasticSearchEngine(index=self.course_index)
            program_engine = ElasticSearchEngine(index=self.program_index)

            course_engine.index(
                "course_info",
                [
                    {
                        "id": "course-v1:A+M1+2026",
                        "content": {"display_name": "Data Engineering"},
                        "raw_display_name": "Data Engineering",
                        "start": "2026-01-01T00:00:00Z",
                    }
                ],
                refresh=True,
            )
            program_engine.index(
                "program",
                [
                    {
                        "id": "prog-1",
                        "uuid": "prog-1",
                        "content": {"title": "Data Path", "display_name": "Data Path"},
                        "raw_title": "Data Path",
                        "start": "2026-03-01T00:00:00Z",
                    }
                ],
                refresh=True,
            )

            q_course = build_elasticsearch_query_dict(
                query_strings=["Data"],
                field_dictionary={TYPE: "course_info"},
            )
            q_program = build_elasticsearch_query_dict(query_strings=["Data"])

            result = search_mixed_discovery(
                course_engine,
                [(self.course_index, q_course), (self.program_index, q_program)],
                sort=[{"start": {"order": "desc"}}],
                size=10,
                from_=0,
            )
            self.assertEqual(result["total"], 2)
            self.assertEqual([hit["_id"] for hit in result["results"]], ["prog-1", "course-v1:A+M1+2026"])
