"""Charge scheduled Scoop work against shared, durable limits. Interactive use stays separate."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
import hashlib
import os
import time

import httpx
from config import cfg


class BudgetStop(RuntimeError):
    """Stop a scheduled batch without treating failed research as an empty result."""


def micros(value):
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and 0 <= amount <= 1_000_000:
            return int((amount * 1_000_000).to_integral_value(rounding=ROUND_CEILING))
    except (InvalidOperation, ValueError):
        pass
    raise BudgetStop("Missing or invalid provider pricing")


@dataclass
class Window:
    reset: datetime
    ceiling: int
    spend: int
    updated: float


def parse_window(info, now):
    try:
        reset = datetime.fromisoformat(info['budget_reset_at'].replace('Z','+00:00'))
        maximum = micros(info['max_budget'])
        spent = micros(info['spend'])
        if reset <= now or maximum < 1:
            raise ValueError()
    except (TypeError, KeyError, AttributeError, ValueError):
        raise BudgetStop('No current LiteLLM budget window') from None
    # Keep at least 35% for interactive traffic, even if a replacement key has a lower limit.
    ceiling = min(micros(cfg['litellm']['scheduled_usd']), maximum * 65 // 100)
    return Window(reset.astimezone(timezone.utc), ceiling, spent, time.monotonic())


def limits(window, mode, now):
    today = now.date()
    if mode == 'weekly':
        # The Sunday job and both recovery tasks belong to the same Monday.
        batch = today + timedelta(days=(-today.weekday()) % 7)
    else:
        batch = today
    return (('window:' + window.reset.isoformat(), window.ceiling),
            (mode + ':' + batch.isoformat(), micros(cfg['litellm']['batch_usd'][mode])))


def scheduled():
    return os.getenv('SCOOP_AUTOMATIC') == '1'


_window = None
_fingerprint = None
_lock = asyncio.Lock()


async def _current(client, endpoint, key):
    global _window, _fingerprint
    stamp = hashlib.sha256(key.encode()).digest()
    now = datetime.now(timezone.utc)
    if (stamp != _fingerprint or _window is None or now >= _window.reset
            or time.monotonic() - _window.updated > 60):
        try:
            r = await client.get(endpoint.removesuffix('/v1')+'/key/info',
                                 headers={'Authorization':'Bearer '+key}, timeout=8)
            r.raise_for_status()
            new = parse_window(r.json()['info'], now)
        except Exception:
            raise BudgetStop('Scheduled research paused because the key budget could not be verified') from None
        if _window and stamp == _fingerprint and _window.reset == new.reset:
            new.spend = max(new.spend, _window.spend)
        _window, _fingerprint = new, stamp
    return _window


async def adjust(buckets, delta):
    from db import get_pool
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        for bucket, cap in buckets:
            await conn.execute("INSERT INTO scoop_model_spend(bucket) VALUES($1) ON CONFLICT DO NOTHING", bucket)
            used = await conn.fetchval(
                """UPDATE scoop_model_spend SET micros=micros+$2::bigint, updated_at=now()
                   WHERE bucket=$1 AND ($3::bigint IS NULL OR micros+$2::bigint <= $3::bigint)
                   RETURNING micros""", bucket, delta, cap)
            if used is None:
                raise BudgetStop('Scheduled research reached its spending limit')


@dataclass
class Hold:
    window: Window
    buckets: tuple
    held: int

    async def finish(self, headers):
        # A failed connection or missing usage header keeps its reservation.
        raw = headers.get('x-litellm-response-cost')
        if raw is None:
            return
        cost = micros(raw)
        delta = cost - self.held
        async with _lock:
            self.window.spend += delta
            if 'x-litellm-key-spend' in headers:
                self.window.spend = max(self.window.spend, micros(headers['x-litellm-key-spend']))
            if delta:
                await adjust(tuple((bucket, None) for bucket, _ in self.buckets), delta)


async def reserve(client, endpoint, key, review):
    if not scheduled():
        return None
    async with _lock:
        try:
            window = await _current(client, endpoint, key)
            mode = os.getenv('SCOOP_BATCH', 'weekly')
            buckets = limits(window, mode, datetime.now(timezone.utc))
            held = micros('0.015' if review else '0.08')
            if window.spend + held > window.ceiling:
                raise BudgetStop('Shared key reserve reached. Scheduled research paused.')
            await adjust(buckets, held)
            window.spend += held
            return Hold(window, buckets, held)
        except BudgetStop:
            raise
        except Exception:
            raise BudgetStop('Scheduled spending could not be reserved') from None


def _meter(event):
    import boto3
    from botocore.config import Config
    from json import dumps, load
    client = boto3.client("lambda", region_name="eu-central-1",
                          config=Config(connect_timeout=3, read_timeout=16,
                                        retries={"max_attempts": 0}))
    response = client.invoke(FunctionName="solace-demo-ai-budget",
                             Payload=dumps(event).encode())
    if response.get("FunctionError"):
        raise RuntimeError("Budget service unavailable")
    return load(response["Payload"])


async def shared_hold(review):
    # Managed tasks always use the calendar-month ledger, including the interactive API.
    if not os.getenv('LITELLM_SECRET_ARN') and not os.getenv('DEMO_BUDGET'):
        return None
    try:
        response = await asyncio.to_thread(_meter, {
            'op':'reserve', 'kind':'review' if review else 'search', 'automatic':scheduled()})
    except Exception:
        raise BudgetStop('Shared budget unavailable') from None
    if not response.get('ok') or not response.get('ticket'):
        raise BudgetStop('Shared budget limit reached' if response.get('reason') == 'limit'
                         else 'Shared budget unavailable')
    return response['ticket']


async def settle(ticket, cost):
    if not ticket:
        return
    try:
        await asyncio.to_thread(_meter, {'op':'finish','ticket':ticket,'cost':cost})
    except Exception:
        # The durable hold is counted in full if we lose a receipt.
        pass
