"""Resolve provider-owned Google citation wrappers to their public publisher URL."""
import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

import httpx


async def _public(host):
    rows = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
        host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM), 4)
    return bool(rows) and all(ipaddress.ip_address(r[4][0]).is_global for r in rows)


async def resolve(reply):
    from llm_gateway import _source
    async with httpx.AsyncClient(timeout=6, follow_redirects=False, trust_env=False) as client:
        for row in reply.get('search_results', []):
            parts = urlsplit(row['url'])
            if parts.hostname != 'vertexaisearch.cloud.google.com':
                continue
            if not parts.path.startswith('/grounding-api-redirect/'):
                raise ValueError('Unrecognized grounding citation')
            async with client.stream('GET', row['url']) as response:
                target = _source({'url':response.headers.get('location')})
                if response.status_code not in (301,302,303,307,308) or not target:
                    raise ValueError('Grounding citation could not be resolved')
            if not await _public(urlsplit(target['url']).hostname):
                raise ValueError('Grounding citation is not a public publisher')
            row['url'] = target['url']
    reply['citations'] = [r['url'] for r in reply.get('search_results', [])]
    return reply
