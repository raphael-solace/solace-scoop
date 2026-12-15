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
