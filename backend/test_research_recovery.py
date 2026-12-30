import asyncio
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest
import digest
import model_budget


def test_empty_public_result_survives_worker_restart_without_research(monkeypatch):
    monkeypatch.setenv('SCOOP_AUTOMATIC','1')
    monkeypatch.setattr(digest,'_PUBLIC_RESULTS',{})
    lookup=AsyncMock(return_value=[])
    stored={}
    async def read(key):return stored.get(key)
    async def write(key,value):stored[key]=value
    async def run():
        with patch('research_cache.read',read),patch('research_cache.write',write):
            assert await digest._cached_public('company',lookup)==[]
            digest._PUBLIC_RESULTS.clear()
            assert await digest._cached_public('company',lookup)==[]
        lookup.assert_awaited_once()
    asyncio.run(run())


def test_failed_public_result_is_not_cached(monkeypatch):
    monkeypatch.setenv('SCOOP_AUTOMATIC','1')
    monkeypatch.setattr(digest,'_PUBLIC_RESULTS',{})
    with patch('research_cache.read',AsyncMock(return_value=None)), \
         patch('research_cache.write',AsyncMock()) as write:
        with pytest.raises(model_budget.BudgetStop):
            asyncio.run(digest._cached_public('company',AsyncMock(side_effect=model_budget.BudgetStop('limit'))))
        write.assert_not_awaited()


def test_weekly_cache_identity_matches_sunday_and_monday(monkeypatch):
    monkeypatch.setenv('SCOOP_AUTOMATIC','1')
    monkeypatch.setenv('SCOOP_BATCH','weekly')
    for day in (date(2026,12,27),date(2026,12,28)):
        class Clock(date):
            @classmethod
            def today(cls):return day
        monkeypatch.setattr(digest,'date',Clock)
        assert digest._research_period()==date(2026,12,28)


def test_partial_portfolio_failure_is_not_saved_as_quiet_news(monkeypatch):
    monkeypatch.setitem(digest.cfg['digest'],'pace_between_companies_sec',0)
    with patch('digest._research_company_with_coverage',AsyncMock(side_effect=[([],1,0),([],0,1)])):
        with pytest.raises(RuntimeError,match='Incomplete account research: 1/2'):
            asyncio.run(digest.generate_signals(['Working','Unavailable'],finalize=False))


def test_primary_research_visits_portfolios_round_robin(monkeypatch):
    monkeypatch.setitem(digest.cfg['digest'],'companies_per_user',20)
    users=[{'companies':[{'name':'A'},{'name':'Shared'}]},
           {'companies':[{'name':'B'},{'name':'Shared'}]}]
    monkeypatch.setattr(digest,'_PUBLIC_RESULTS',{})
    with patch('research_cache.read',AsyncMock(return_value=None)), \
         patch('research_cache.write',AsyncMock()), \
         patch('digest._research_company_batch',AsyncMock(return_value={'A':[],'B':[],'Shared':[]})) as query:
        asyncio.run(digest.warm_weekly_research(users,date(2026,12,28)))
        assert query.await_args.args[0]==['A','B','Shared']


def test_rejected_auth_does_not_consume_missing_cost_reservation(monkeypatch):
    import httpx
    import llm_gateway
    monkeypatch.delenv('LITELLM_SECRET_ARN',raising=False)
    monkeypatch.setenv('LITELLM_KEY','test-placeholder')
    response=httpx.Response(401,request=httpx.Request('POST',llm_gateway.API_ROOT),json={'error':'unauthorized'})
    hold=type('Hold',(),{'finish':AsyncMock()})()
    with patch('httpx.AsyncClient.post',AsyncMock(return_value=response)), \
         patch('model_budget.reserve',AsyncMock(return_value=hold)), \
         patch('model_budget.shared_hold',AsyncMock(return_value='ticket')), \
         patch('model_budget.settle',AsyncMock()) as settle:
        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(llm_gateway.complete('sys','prompt',review=False,tokens=500))
        settle.assert_awaited_once_with('ticket','0')
        assert hold.finish.await_args.args[0]['x-litellm-response-cost']=='0'


def test_paused_profiles_are_preserved_but_cannot_receive_mail():
    import run_digest,send_email
    user={'email':'person@solace.com','companies':[{'name':'Acme'}],'delivery_paused':True}
    assert not run_digest._eligible_user(user)
    with patch('send_email.send_raw_email') as send:
        with pytest.raises(RuntimeError,match='paused'):
            asyncio.run(send_email.send_digest_email(user,[]))
        with pytest.raises(RuntimeError,match='paused'):
            asyncio.run(send_email.send_breaking_scoop_email(user,{}))
        send.assert_not_called()
    assert user['companies']==[{'name':'Acme'}]


def test_scheduled_search_uses_bounded_news_prompt(monkeypatch):
    monkeypatch.setenv('SCOOP_AUTOMATIC','1')
    reply={'choices':[{'message':{'content':'[]'}}],'search_results':[]}
    with patch('digest._call_model',AsyncMock(return_value=reply)) as call:
        asyncio.run(digest._run_company_query({'name':'weekly','prompt':'Find news at {company}'},'Example Bank',{}))
        prompt=call.await_args.kwargs['prompt']
        assert len(prompt)<1800
        assert 'Example Bank' in prompt and 'exact HTTPS article URLs' in prompt
        assert call.await_args.kwargs['provider']=='gpt'
        assert call.await_args_list[0].kwargs['research_model']=='gemini-3.8-flash'


def test_gateway_deadline_cancels_stalled_request_and_keeps_ambiguous_hold(monkeypatch):
    import httpx,llm_gateway
    monkeypatch.setenv('SCOOP_AUTOMATIC','1')
    monkeypatch.delenv('LITELLM_SECRET_ARN',raising=False)
    monkeypatch.setenv('LITELLM_KEY','test-placeholder')
    original=asyncio.wait_for
    limits=[]
    async def stalled(*args,**kwargs):await asyncio.Future()
    async def deadline(coro,timeout):
        limits.append(timeout)
        return await original(coro,0.001)
    hold=type('Hold',(),{'finish':AsyncMock()})()
    with patch('httpx.AsyncClient.post',stalled), \
         patch('llm_gateway.asyncio.wait_for',deadline), \
         patch('model_budget.reserve',AsyncMock(return_value=hold)), \
         patch('model_budget.shared_hold',AsyncMock(return_value='ticket')), \
         patch('model_budget.settle',AsyncMock()) as settle:
        with pytest.raises(httpx.ReadTimeout,match='deadline'):
            asyncio.run(llm_gateway.complete('sys','prompt',review=False,tokens=500))
        assert limits==[60]
        settle.assert_not_awaited()
        hold.finish.assert_not_awaited()


def test_provider_citation_wrappers_resolve_without_following_arbitrary_links():
    import grounding,httpx
    from contextlib import asynccontextmanager
    reply={'search_results':[{'url':'https://vertexaisearch.cloud.google.com/grounding-api-redirect/test'}]}
    @asynccontextmanager
    async def stream(*args,**kwargs):
        yield httpx.Response(302,headers={'Location':'https://news.example.org/article'})
    with patch('grounding.httpx.AsyncClient.stream',stream), \
         patch('grounding._public',AsyncMock(return_value=True)) as public:
        asyncio.run(grounding.resolve(reply))
        assert reply['search_results'][0]['url']=='https://news.example.org/article'
        public.assert_awaited_once_with('news.example.org')
    reply={'search_results':[{'url':'https://vertexaisearch.cloud.google.com/grounding-api-redirect/test'}]}
    with patch('grounding.httpx.AsyncClient.stream',stream),patch('grounding._public',AsyncMock(return_value=False)):
        with pytest.raises(ValueError,match='public publisher'):
            asyncio.run(grounding.resolve(reply))


def test_warming_reuses_existing_successful_company_checkpoints(monkeypatch):
    monkeypatch.setattr(digest,'_PUBLIC_RESULTS',{})
    users=[{'companies':[{'name':'A'}]}]
    with patch('research_cache.read',AsyncMock(return_value=[])), \
         patch('digest._research_company_batch',AsyncMock()) as search:
        asyncio.run(digest.warm_weekly_research(users,date(2026,12,28)))
        search.assert_not_awaited()


def test_batch_cannot_infer_quiet_accounts_from_omitted_results():
    reply={'choices':[{'message':{'content':'{}'}}],'search_results':[]}
    with patch('digest._call_model',AsyncMock(return_value=reply)),patch('grounding.resolve',AsyncMock()):
        with pytest.raises(ValueError,match='omitted an account'):
            asyncio.run(digest._research_company_batch(['A','B'],date.today()))


def test_batch_retries_formatting_without_repeating_paid_discovery():
    evidence={'choices':[{'message':{'content':'Public search evidence'}}],'search_results':[]}
    malformed={'choices':[{'message':{'content':'{broken'}}]}
    valid={'choices':[{'message':{'content':'{"A": []}'}}]}
    with patch('digest._call_model',AsyncMock(side_effect=[evidence,malformed,valid])) as calls, \
         patch('grounding.resolve',AsyncMock()):
        assert asyncio.run(digest._research_company_batch(['A'],date.today()))=={'A':[]}
        assert calls.await_count==3
        assert calls.await_args_list[0].kwargs['research_model']=='gemini-2.5-flash'
        assert all(c.kwargs['provider']=='gpt' for c in calls.await_args_list[1:])
