"""Typed search preserves backend behavior without accepting filter grammar."""
import pytest

from pipeline.search_query import Junction, Match, SearchQuery, all_of, any_of, domain_tags_filter
from pipeline.vector_store import MarqoStore, VectorStoreError, marqo_search_request


def test_typed_search_roundtrip_through_real_marqo_adapter(fake_marqo):
    index = fake_marqo.add_index('typed', [
        {'_id': 'a', 'instance': 'a', 'doc_id': 'd1', 'text': 'water'},
        {'_id': 'b', 'instance': 'b', 'doc_id': 'd2', 'text': 'water'},
    ])
    result = MarqoStore().search('typed', SearchQuery(text='water', filters=Match('instance', 'a'), limit=1))
    assert [hit['_id'] for hit in result['hits']] == ['a']
    assert index.searches[-1]['filter_string'] == 'instance:(a)'


def test_hybrid_configuration_is_encoded_only_for_marqo():
    query = SearchQuery(text='milk', filters=all_of(Match('is_reference', False),
        any_of('instance', ['a', 'b']), domain_tags_filter(['species:cattle'])),
        mode='hybrid', alpha=0.0, ranking_method='normalize_linear', rrf_k=30, limit=120)
    request = marqo_search_request(query)
    assert request['hybrid_parameters']['alpha'] == 0.0
    assert request['hybrid_parameters']['rankingMethod'] == 'normalize_linear'
    assert request['filter_string'] == 'is_reference:false AND (instance:(a) OR instance:(b)) AND domain_tags:(|species:cattle|)'
    assert request['limit'] == 120


def test_filter_values_are_escaped_not_interpreted_as_operators():
    request = marqo_search_request(SearchQuery(filters=Match('instance', r'a) OR instance:(b\c')))
    assert request['filter_string'] == r'instance:(a\) OR instance:\(b\\c)'
    assert marqo_search_request(SearchQuery(filters=any_of('instance', [])))['filter_string'] == 'doc_id:__none__'


@pytest.mark.parametrize('field,value', [('bad field', 'a'), ('instance', []), ('instance', None)])
def test_unsupported_filter_inputs_fail(field, value):
    with pytest.raises(ValueError):
        Match(field, value)


def test_store_refuses_an_untyped_search_request(fake_marqo):
    fake_marqo.add_index('typed')
    with pytest.raises(VectorStoreError, match='SearchQuery'):
        MarqoStore().search('typed', {'filter_string': 'instance:(a)'})


@pytest.mark.parametrize("operator,clauses", [("bad", (Match("a", "b"),)), ("all", ()), ("any", ("raw",))])
def test_invalid_junctions_fail(operator, clauses):
    with pytest.raises(ValueError):
        Junction(operator, clauses)
