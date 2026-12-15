"""Read publication metadata for article links independently returned by web search."""
from __future__ import annotations

import asyncio
from datetime import date
from html.parser import HTMLParser
import ipaddress
import json
import re
import socket
from urllib.parse import urlsplit

import httpx


class Publication(HTMLParser):
    def __init__(self):
        super().__init__()
        self.dates = set()
        self.title = ''
        self.ld = None
        self.in_title = False
        self.page_title = ''

    def remember_date(self, value):
        try:
            self.dates.add(date.fromisoformat(value.strip()[:10]).isoformat())
        except (AttributeError, ValueError):
            pass

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == 'title':
            self.in_title = True
        if tag == 'script' and fields.get('type') == 'application/ld+json':
            self.ld = ''
        if tag != 'meta':
            return
        key = fields.get('property') or fields.get('name') or fields.get('itemprop') or ''
        value = fields.get('content') or ''
        if key.lower() in {'article:published_time', 'datepublished', 'og:published_time',
                           'parsely-pub-date', 'publication_date', 'dc.date.issued'}:
            self.remember_date(value)
        if key.lower() == 'og:title':
            self.title = value

    def handle_data(self, data):
        if self.ld is not None:
            self.ld += data
        elif self.in_title:
            self.page_title += data

    def handle_endtag(self, tag):
        if tag == 'title':
            self.in_title = False
        if tag != 'script' or self.ld is None:
            return
        text, self.ld = self.ld, None
        try:
            obj = json.loads(text)
        except (ValueError, RecursionError):
            return
        rows = obj if isinstance(obj, list) else [obj]
        if isinstance(obj, dict) and isinstance(obj.get('@graph'), list):
            rows = obj['@graph']
        for row in rows:
            if not isinstance(row, dict) or row.get('@type') not in ('Article', 'NewsArticle', 'BlogPosting', 'PressRelease'):
                continue
            self.remember_date(row.get('datePublished'))
            if not self.title and isinstance(row.get('headline'), str):
                self.title = row['headline']

    def result(self):
        title = ' '.join((self.title or self.page_title).split())[:350]
        if len(self.dates) != 1 or not title:
            return {}
        return {'date': next(iter(self.dates)), 'title': title}


async def _read(url: str) -> dict:
    parts = urlsplit(url)
    host = parts.hostname or ''
    if (parts.scheme != 'https' or parts.netloc.lower() != host or not parts.path.strip('/')
            or parts.query or parts.fragment or len(url) > 1500
            or not re.fullmatch(r'[a-z0-9.-]+\.[a-z]{2,63}', host)
            or '..' in host or any(ord(c) < 33 or c == '\\' for c in url)):
        return {}
    # Use the validated address for the connection and the publisher name for TLS.
    rows = await asyncio.get_running_loop().getaddrinfo(host, 443, family=socket.AF_INET,
                                                         type=socket.SOCK_STREAM)
    ips = [ipaddress.IPv4Address(row[4][0]) for row in rows]
    if not ips or any(not ip.is_global or ip.is_multicast for ip in ips):
        return {}
    pinned = parts._replace(netloc=str(ips[0])).geturl()
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=4) as client:
        async with client.stream('GET', pinned, extensions={'sni_hostname':host},
                                 headers={'Host':host, 'Accept':'text/html', 'Accept-Encoding':'identity',
                                          'User-Agent':'Scoop/1.0 (article date verification)'}) as result:
            if (result.status_code != 200 or result.headers.get('content-encoding','identity') != 'identity'
                    or result.headers.get('content-type','').split(';')[0].strip().lower() != 'text/html'):
                return {}
            buf = bytearray()
            async for chunk in result.aiter_raw(chunk_size=16384):
                buf.extend(chunk)
                if len(buf) >= 262144 or b'</head>' in buf[-16400:].lower():
                    break
    parser = Publication()
    parser.feed(buf.decode('utf-8', errors='replace'))
    return parser.result()


async def fill_dates(reply: dict, selected: set[str], normalize) -> None:
    """Never use a link from a note, model text or citation annotation as a fetch target."""
    urls = set(reply.get('search_tool_urls') or [])
    pending = {}
    for row in reply.get('search_results', []):
        url = row.get('url') if isinstance(row, dict) else None
        if not url or url not in urls or row.get('date') or normalize(url) not in selected:
            continue
        pending[url] = row
        if len(pending) >= 4:
            break

    async def lookup(url, row):
        try:
            metadata = await asyncio.wait_for(_read(url), timeout=6)
        except (OSError, ValueError, httpx.HTTPError, AssertionError, RecursionError):
            return
        if metadata:
            row.update(metadata)

    await asyncio.gather(*(lookup(url, row) for url, row in pending.items()))
