# LT search adaptation

Base: official edx-search 5.0.0 source archive retained in Goal B evidence.
LT API and filter generators: Learningtribes/edx-search 86ca377c34492ffac4633f342bd0c95c099b8398.
`upstream_elastic.py` preserves the genuine upstream engine. `elastic.py` extends it for LT typed documents, filters, targeting gates and facets using current Elasticsearch APIs. Python 2 names in the selected LT files are removed. No production indices are used.

Program and mixed catalog HTTP views/helpers are ported from the same immutable LT commit, preserving the upstream 5.0 course handlers. Python 3 strings and Django 5 gettext are used. Source retrieval: https://raw.githubusercontent.com/Learningtribes/edx-search/86ca377c34492ffac4633f342bd0c95c099b8398/search/views.py . Runtime HTTP/ES acceptance is required separately.

## Test suite boundary on `py3-master`

Upstream 5.0.0 test modules that depend on Meilisearch (`test_meilisearch.py`), removed upstream API helpers (`test_api_timing_events.py`, `test_api_single_value.py`, `test_api_multi_value.py`, `test_course_discovery.py`), or upstream ES5/short-description `DemoCourse` fixtures (`test_api_mock_engine.py`, `ElasticSearchUrlTest` in `test_views.py`) are kept untouched as upstream baseline files while CI executes LT's mock-engine and discovery unit suites (`test_lt_discovery_py313.py`) plus `test_lt_elastic_integration.py` against live Elasticsearch.
