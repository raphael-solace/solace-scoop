"""Durable public search results shared by scheduled research and its recoveries."""
import hashlib
import json
import os

VERSION = 'litellm-public-v3'


def identifier(key):
    model = os.getenv('LITELLM_RESEARCH_MODEL', 'azure-gpt-5.6-luna')
    weekly = os.getenv('LITELLM_WEEKLY_MODEL', 'gemini-3.8-flash')
    return hashlib.sha256(json.dumps([VERSION, model, weekly, key], default=str).encode()).hexdigest()


async def read(key):
    from db import get_pool
    pool = await get_pool()
    async with pool.acquire() as conn:
        value = await conn.fetchval(
            'select items from scoop_research_cache where cache_key=$1 and expires_at>now()',
            identifier(key),
        )
    return json.loads(value) if isinstance(value, str) else value


async def write(key, items):
    from db import get_pool
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """insert into scoop_research_cache(cache_key,items,expires_at)
               values($1,$2::jsonb,now()+interval '8 days')
               on conflict(cache_key) do update set items=excluded.items,
                 created_at=now(),expires_at=excluded.expires_at""",
            identifier(key), json.dumps(items),
        )
