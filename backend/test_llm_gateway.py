import asyncio
import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import llm_gateway as gateway


def payload():
    return {"status": "completed", "output": [
        {"type": "web_search_call", "status": "completed", "action": {"sources": [
            {"url": "https://example.org/a"}, {"url": "http://example.org/other"},
            {"url": "https://user:password@example.org/"}, {"url": "javascript:alert(1)"}]}},
        {"type": "message", "content": [{"type": "output_text", "text": "[]", "annotations": [
            {"type": "url_citation", "url": "https://example.org/a", "title": "Article"}]}]}]}


def test_evidence():
    result = gateway.decode_search(payload())
    assert result["search_results"] == [{"url": "https://example.org/a", "title": "Article"}]
    assert result["citations"] == ["https://example.org/a"]


def test_reject_partial_or_unsearched_reply():
    for obj in [dict(payload(), status="incomplete"), dict(payload(), output=payload()["output"][1:])]:
        with pytest.raises(ValueError):
            gateway.decode_search(obj)


def test_destination_pinned_and_key_required(monkeypatch):
    monkeypatch.setenv("LITELLM_URL", gateway.API_ROOT + ".invalid")
    with pytest.raises(RuntimeError):
        gateway.endpoint()
    monkeypatch.delenv("LITELLM_KEY", raising=False)
    with pytest.raises(RuntimeError, match="key missing"):
        asyncio.run(gateway.complete("sys", "input", review=True, tokens=50))


@pytest.mark.parametrize("review", [False, True])
def test_transport(monkeypatch, review):
    monkeypatch.delenv("DEMO_BUDGET", raising=False)
    monkeypatch.delenv("LITELLM_SECRET_ARN", raising=False)
    monkeypatch.setenv("LITELLM_URL", gateway.API_ROOT + "/")
    monkeypatch.setenv("LITELLM_KEY", "test-placeholder")
    result = {"choices": [{"message": {"content": "[]"}, "finish_reason": "stop"}]} if review else payload()
    response = httpx.Response(200, json=result, request=httpx.Request("POST", gateway.API_ROOT))
    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=response)) as call:
        reply = asyncio.run(gateway.complete("sys", "input", review=review, tokens=50))
    assert reply["choices"][0]["message"]["content"] == "[]"
    assert call.await_args.args[0] == gateway.API_ROOT + ("/chat/completions" if review else "/responses")
    body = call.await_args.kwargs["json"]
    assert "test-placeholder" not in json.dumps(body)
    if not review:
        assert body["tool_choice"] == "required" and body["store"] is False


def test_publisher_metadata_does_not_use_modified_or_conflicting_dates():
    from publication import Publication
    meta = Publication()
    meta.feed('<title>Report</title><meta property="article:modified_time" content="2026-03-10">')
    assert not meta.result()
    meta.feed('<script type="application/ld+json">{"@type":"NewsArticle","datePublished":"2026-03-04"}</script>')
    assert meta.result() == {'title':'Report','date':'2026-03-04'}
    meta.feed('<meta property="article:published_time" content="2026-03-07T04:00Z">')
    assert not meta.result()


def test_only_lookup_selected_search_tool_results_without_dates():
    import publication
    reply = gateway.decode_search(payload())
    untrusted = "https://news.example.org/untrusted"
    reply["search_results"].append({"url":untrusted})
    with patch("publication._read", AsyncMock(return_value={"title":"Headline","date":"2026-03-04"})) as call:
        asyncio.run(publication.fill_dates(reply,{untrusted, "https://example.org/a"},str))
        call.assert_awaited_once_with("https://example.org/a")
        assert reply["search_results"][0]["date"] == "2026-03-04"
        assert not reply["search_results"][1].get("date")


def test_lookup_rejects_private_or_unexpected_destinations():
    import publication
    async def check():
        with patch.object(asyncio.get_running_loop(), 'getaddrinfo',
                          AsyncMock(return_value=[(None,None,None,None,('127.0.0.1',443))])), \
             patch('publication.httpx.AsyncClient') as client:
            for url in ('https://news.example.org/article', 'https://example.org:8080/a',
                        'https://user@example.org/a', 'https://example.org/a?query=1', 'http://example.org/a'):
                assert not await publication._read(url)
            client.assert_not_called()
    asyncio.run(check())


def test_scheduled_windows_and_smaller_keys():
    from datetime import datetime, timezone
    import model_budget as b
    sunday = datetime(2026,12,20,19,tzinfo=timezone.utc)
    monday = datetime(2026,12,21,3,tzinfo=timezone.utc)
    info = dict(max_budget=200, spend=3.14, budget_reset_at='2027-01-01T00:00:00Z')
    window = b.parse_window(info,sunday)
    assert window.ceiling == b.micros(65)
    assert b.limits(window,'weekly',sunday) == b.limits(window,'weekly',monday)
    assert b.limits(window,'daily',sunday) != b.limits(window,'daily',monday)
    assert b.parse_window({**info,'max_budget':50},sunday).ceiling == b.micros(32.50)
    for bad in [None, -1, 'nan', 'inf']:
        with pytest.raises(b.BudgetStop):
            b.parse_window({**info,'spend':bad},sunday)


def test_manual_reserve_and_reconciliation(monkeypatch):
    from datetime import datetime, timezone
    import model_budget as b
    async def run():
        window=b.Window(datetime(2030,1,1,tzinfo=timezone.utc),b.micros(130),b.micros(130),0)
        with patch.object(b,'_current',AsyncMock(return_value=window)), patch.object(b,'adjust',AsyncMock()) as adjust:
            monkeypatch.setenv('SCOOP_AUTOMATIC','1')
            with pytest.raises(b.BudgetStop):
                await b.reserve(None,'url','secret',False)
            adjust.assert_not_awaited()
            window.spend=0
            hold=await b.reserve(None,'url','secret',False)
            assert window.spend==b.micros('.08')
            await hold.finish({'x-litellm-response-cost':'0.0123451'})
            assert window.spend==12346
            assert adjust.await_args.args[1] == 12346-80000
            hold=await b.reserve(None,'url','secret',True)
            await hold.finish({})
            assert window.spend==12346+15000
            monkeypatch.delenv('SCOOP_AUTOMATIC')
            window.spend=b.micros(130)
            assert await b.reserve(None,'url','secret',False) is None
    asyncio.run(run())


def test_no_budget_info_does_not_spend(monkeypatch):
    import model_budget as b
    monkeypatch.setenv('SCOOP_AUTOMATIC','1')
    monkeypatch.setattr(b,'_window',None)
    with pytest.raises(b.BudgetStop):
        asyncio.run(b.reserve(None,gateway.API_ROOT,'test',False))


def test_cache_isolation_and_query_plan(monkeypatch):
    import digest
    monkeypatch.setenv('SCOOP_AUTOMATIC','1')
    monkeypatch.setattr(digest,'_PUBLIC_RESULTS',{})
    monkeypatch.setattr('research_cache.read', AsyncMock(return_value=None))
    monkeypatch.setattr('research_cache.write', AsyncMock())
    original=[{'headline':'Public','sources':['a']}]
    lookup=AsyncMock(return_value=original)
    async def run():
        first=await digest._cached_public('company',lookup)
        first[0]['sources'].append('private')
        second=await digest._cached_public('company',lookup)
        assert second[0]['sources']==['a']
        lookup.assert_awaited_once()
        with patch.object(digest,'_run_company_query',AsyncMock(return_value=original)) as search:
            await digest._research_company_with_coverage('Example',{})
            await digest._research_company_with_coverage('Example',{})
            assert search.await_count==1
            monkeypatch.setenv('SCOOP_BATCH','daily')
            await digest._research_company_with_coverage('Example',{})
            assert search.await_count==2
            assert search.await_args.kwargs['days_override']==1
    asyncio.run(run())
    monkeypatch.delenv("SCOOP_AUTOMATIC")
    combined=' '.join(q['prompt'] for q in digest._query_plan(False))
    assert all(q['prompt'] in combined for q in digest.QUERY_TYPES)


def test_rotate_weekdays_and_keep_all_companies():
    from run_digest import _weekday_sample
    from datetime import date, timedelta
    names = list('ABCDEFGHIJ')
    batches = [_weekday_sample(names,2,date(2026,12,14)+timedelta(days=i)) for i in range(5)]
    assert sorted(sum(batches,[])) == names
    assert _weekday_sample(names,2,date(2026,12,21)) == batches[0]


@pytest.mark.parametrize('automatic', [True,False])
def test_shared_monthly_gate(monkeypatch,automatic):
    import model_budget as b
    monkeypatch.setenv('LITELLM_SECRET_ARN','private')
    monkeypatch.setenv('SCOOP_AUTOMATIC',str(int(automatic)))
    async def run():
        with patch.object(b,'_meter',return_value={'ok':False,'reason':'limit'}) as call:
            with pytest.raises(b.BudgetStop):
                await b.shared_hold(False)
            assert call.call_args.args[0]['automatic'] == automatic
        with patch.object(b,'_meter',return_value={'ok':True,'ticket':'test'}) as call:
            await b.settle(await b.shared_hold(True),'0.005')
            assert call.call_args.args[0] == {'op':'finish','ticket':'test','cost':'0.005'}
    asyncio.run(run())
