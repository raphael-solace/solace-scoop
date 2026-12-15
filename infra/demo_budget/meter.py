"""Private, IAM-only Lambda. Inputs are cost classes and receipts, never user prompts."""
import json
import os
import random
import secrets
import time
import urllib.request
from datetime import datetime, timezone, date
from decimal import Decimal, ROUND_CEILING
from xml.etree import ElementTree

import boto3
from botocore.config import Config

# Dollar ceiling with a further 5% margin at the official daily EUR reference rate.
MICRO = 1_000_000
HOLDS = {'search': 80000, 'review': 15000, 'design': 20000, 'retail': 10000,
         'mesh': 300000}
ECB = 'https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml'
INFO = 'https://lite-llm.mymaas.net/key/info'
cfg = Config(connect_timeout=2, read_timeout=4, retries={'max_attempts':1})
clients = {}


def client(name):
    if name not in clients:
        clients[name] = boto3.client(name, config=cfg)
    return clients[name]


def micro(raw):
    amount = Decimal(str(raw))
    if not amount.is_finite() or not 0 <= amount <= 1_000_000:
        raise ValueError('amount')
    return int((amount * MICRO).to_integral_value(rounding=ROUND_CEILING))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def get(url, headers):
    with urllib.request.build_opener(NoRedirect).open(
            urllib.request.Request(url, headers=headers), timeout=4) as r:
        return r.read(128000)


def refresh_rate(state, now):
    if state.get('fx_checked', 0) < now.timestamp() - 6*3600:
        try:
            xml = ElementTree.fromstring(get(ECB, {}))
            cube = xml.find('.//{*}Cube[@time]')
            usd = Decimal(cube.find('{*}Cube[@currency="USD"]').get('rate'))
            day = date.fromisoformat(cube.get('time'))
            if not (Decimal('0.5') < usd < 2 and 0 <= (now.date()-day).days <= 7):
                raise ValueError('fx')
            state.update(fx=str(usd), fx_day=day.isoformat(), fx_checked=int(now.timestamp()))
        except Exception:
            if 'fx' not in state:
                raise
            state['fx_checked'] = int(now.timestamp())-5*3600
    if (now.date()-date.fromisoformat(state['fx_day'])).days > 7:
        raise ValueError('stale rate')
    state['cap'] = min(100 * MICRO, int(95 * MICRO * Decimal(state['fx'])))


def read_provider(now):
    secret = client('secretsmanager').get_secret_value(SecretId=os.environ['SECRET_ARN'])
    obj = json.loads(secret['SecretString'])
    if obj['base_url'] != 'https://lite-llm.mymaas.net/v1':
        raise ValueError('gateway')
    info = json.loads(get(INFO, {'Authorization':'Bearer '+obj['api_key']}))['info']
    reset = datetime.fromisoformat(info['budget_reset_at'].replace('Z','+00:00'))
    if reset <= now or info.get('blocked'):
        raise ValueError('window')
    return secret['VersionId'] + '/' + reset.isoformat(), micro(info['spend']), micro(info['max_budget'])


def observe(s, now, provider):
    # A new key or a rolling provider reset cannot reset the calendar-month ledger.
    ident, spend, maximum = provider
    month = now.strftime('%Y-%m')
    last = s.get('last', {})
    if s.get('month') != month:
        # A continuing 30-day window crosses midnight. Carry its last sample as baseline.
        initial = max(0, spend - last.get(ident, 0))
        s.update(month=month, observed=initial, local=initial, pending={}, last={})
    else:
        s['observed'] += max(0, spend - last.get(ident,0))
    s['last'][ident] = max(spend, last.get(ident,0))
    s['provider_spend'] = s['last'][ident]
    s['provider_max'] = maximum
    s['sampled'] = int(now.timestamp())


def transact(s, event, now):
    op = event['op']
    stamp = int(now.timestamp())
    for ident,(amount,until) in list(s['pending'].items()):
        if until <= stamp:
            s['local'] += amount
            del s['pending'][ident]
    if op == 'finish':
        token = event['ticket']
        if token in s['pending']:
            amount = micro(event['cost']) if event.get('cost') is not None else s['pending'][token][0]
            s['local'] += amount
            del s['pending'][token]
        return {'ok':True}
    held = sum(v[0] for v in s['pending'].values())
    used = max(s['observed'], s['local']) + held
    ceiling = s['cap']
    automatic = (event.get('automatic') is True)
    share = 65 if automatic else 100
    available = min(ceiling * share // 100 - used,
                    s['provider_max'] * share // 100 - s['provider_spend'] - held)
    if op in ('status','sample'):
        return dict(ok=True, month=s['month'], limit=ceiling, scheduled_limit=ceiling*65//100,
                    committed=used, observed=s['observed'], remaining=max(0,available),
                    usd_per_eur=s['fx'], rate_date=s['fx_day'], pending=len(s['pending']))
    if op != 'reserve' or event.get('kind') not in HOLDS:
        return {'ok':False,'reason':'invalid'}
    hold = HOLDS[event['kind']]
    if available < hold:
        return {'ok':False,'reason':'limit'}
    token = secrets.token_hex(16)
    s['pending'][token] = [hold,stamp+300]
    return {'ok':True,'ticket':token}


def run(event):
    db = client('dynamodb')
    args = dict(TableName=os.environ['TABLE'], Key={'pk':{'S':'meter'}})
    for _ in range(10):
        now = datetime.now(timezone.utc)
        record = db.get_item(**args, ConsistentRead=True).get('Item',{})
        rev = int(record.get('rev',{}).get('N','0'))
        s = json.loads(record.get('ledger',{}).get('S','{}'))
        if event['op'] != 'finish':
            refresh_rate(s,now)
            if (event['op'] != 'reserve' or now.timestamp() - s.get('sampled',0) >= 45
                    or s.get('month') != now.strftime('%Y-%m')):
                observe(s,now,read_provider(now))
        result = transact(s,event,now)
        try:
            db.update_item(**args, ConditionExpression='attribute_not_exists(rev) OR rev=:old',
                           UpdateExpression='SET rev=:new, ledger=:value',
                           ExpressionAttributeValues={':old':{'N':str(rev)},':new':{'N':str(rev+1)},
                                                      ':value':{'S':json.dumps(s,separators=(',',':'))}})
            return result
        except db.exceptions.ConditionalCheckFailedException:
            time.sleep(random.uniform(.02,.15))
    return {'ok':False, 'reason':'busy'}


def handler(event, context):
    try:
        result = run(event)
        if event.get('op') == 'sample' or not result.get('ok'):
            print(json.dumps(result))
        return result
    except Exception as exc:
        print(json.dumps({'event':'meter_error','type':type(exc).__name__}))
        return {'ok':False, 'reason':'unavailable'}
