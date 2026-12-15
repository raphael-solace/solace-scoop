"""In-cluster OpenAI chat adapter. Only approved demo models and no user-selected upstream."""
import asyncio
import hmac
import json
import logging
import os
import time
from decimal import Decimal
import aiohttp
from aiohttp import web
import boto3
from botocore.config import Config

ROOT = 'https://lite-llm.mymaas.net/v1'
REGION = 'eu-central-1'
MODELS = {'azure-gpt-4o-mini': ('0.15','0.60'), 'gpt-6-luna': ('0.11','0.55')}
CONFIG = Config(connect_timeout=3, read_timeout=16, retries={'max_attempts':0})
_limiter = asyncio.Semaphore(8)
_cache_lock = asyncio.Lock()
_cached = None
_clients = {}


def client(name):
    if name not in _clients:
        _clients[name] = boto3.client(name, region_name=REGION, config=CONFIG)
    return _clients[name]


def meter(**payload):
    r = client('lambda').invoke(FunctionName='solace-demo-ai-budget',Payload=json.dumps(payload).encode())
    if r.get('FunctionError'):
        raise RuntimeError()
    return json.load(r['Payload'])


async def credential():
    global _cached
    async with _cache_lock:
        if not _cached or time.monotonic() >= _cached[0]:
            r = await asyncio.to_thread(client('secretsmanager').get_secret_value,
                                        SecretId='solace-demos/litellm')
            config = json.loads(r['SecretString'])
            if config['base_url'] != ROOT or not config['api_key']:
                raise RuntimeError()
            _cached = (time.monotonic()+120,config['api_key'])
        return _cached[1]


def usage_cost(model, usage):
    if not usage or not isinstance(usage,dict):
        return None
    a,b = MODELS[model]
    tokens = [int(usage.get(k,0)) for k in ('prompt_tokens','completion_tokens')]
    if min(tokens) < 0 or sum(tokens) == 0:
        return None
    # LiteLLM streaming returns usage but may omit the final dollar amount.
    return str((Decimal(a)*tokens[0]+Decimal(b)*tokens[1])/1000000)


def error(status):
    return web.json_response({'error':{'message':'Demo AI budget reached.' if status==429
                                  else 'Demo inference unavailable.', 'type':'api_error'}},status=status)


async def proxy(request):
    if not hmac.compare_digest(request.headers.get('Authorization','').encode(),
                               b'Bearer '+os.environ['ROUTE_KEY'].encode()):
        return error(401)
    if request.method=='GET':
        return web.json_response({'object':'list','data':[{'id':k,'object':'model','owned_by':'demo'} for k in MODELS]})
    try:
        body = await request.json()
        model = body.get('model','').removeprefix('openai/')
        if model not in MODELS or not isinstance(body.get('messages'),list):
            return error(400)
        body['model'] = model
        streaming = body.get('stream') is True
        if streaming:
            body['stream_options'] = {'include_usage':True}
        allowed = {'model','messages','tools','tool_choice','parallel_tool_calls','stop','temperature',
                   'stream','stream_options','max_tokens','max_completion_tokens','top_p','seed',
                   'frequency_penalty','presence_penalty','response_format','reasoning_effort'}
        body = {k:v for k,v in body.items() if k in allowed}
        if any(t.get('type') != 'function' for t in (body.get('tools') or [])):
            return error(400)
        for k in ('max_tokens','max_completion_tokens'):
            if k in body:
                body[k] = min(8192,max(1,int(body[k])))
        if not any(k in body for k in ('max_tokens','max_completion_tokens')):
            body['max_tokens'] = 4096
    except Exception:
        return error(400)
    if _limiter.locked():
        return error(503)
    async with _limiter:
        try:
            key = await credential()
            hold = await asyncio.to_thread(meter,op='reserve',kind='mesh')
            if not hold.get('ok'):
                return error(429 if hold.get('reason')=='limit' else 503)
            ticket = hold['ticket']
        except Exception:
            return error(503)
        cost = None
        usage = None
        reply = None
        try:
            async with request.app[session_key].post(ROOT+'/chat/completions',json=body,
                       headers={'Authorization':'Bearer '+key},allow_redirects=False) as upstream:
                if upstream.status != 200:
                    print('upstream_status',upstream.status)
                    return error(upstream.status if upstream.status in (400,429) else 502)
                cost = upstream.headers.get('x-litellm-response-cost')
                if not streaming:
                    data = await upstream.json(content_type=None)
                    usage = data.get('usage')
                    return web.json_response(data)
                if not upstream.headers.get('Content-Type','').startswith('text/event-stream'):
                    return error(502)
                reply = web.StreamResponse(headers={'Content-Type':'text/event-stream','Cache-Control':'no-store'})
                await reply.prepare(request)
                async for line in upstream.content:
                    if line.startswith(b'data:') and b'"usage"' in line:
                        try:
                            usage = json.loads(line[5:]).get('usage') or usage
                        except Exception:
                            pass
                    await reply.write(line)
                await reply.write_eof()
                return reply
        except Exception as exc:
            print('proxy_error',type(exc).__name__)
            if reply is not None:
                reply.force_close()
                return reply
            return error(502)
        finally:
            try:
                charge = cost if cost and float(cost)>0 else usage_cost(model,usage)
                await asyncio.to_thread(meter,op='finish',ticket=ticket,cost=charge)
            except Exception:
                pass  # The full hold remains charged on accounting failures.


session_key = web.AppKey('session',aiohttp.ClientSession)


async def session(app):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=150,connect=7),
                                     read_bufsize=512*1024,trust_env=False) as s:
        app[session_key]=s
        yield


async def health(request):
    return web.Response(text='ok')


if __name__=='__main__':
    logging.getLogger('aiohttp.server').disabled = True
    if len(os.environ.get('ROUTE_KEY','')) < 32:
        raise SystemExit('Missing route key')
    app = web.Application(client_max_size=2*1024*1024)
    app.cleanup_ctx.append(session)
    app.router.add_get('/health',health)
    app.router.add_get('/v1/models',proxy)
    app.router.add_post('/v1/chat/completions',proxy)
    web.run_app(app,host='0.0.0.0',port=8080,access_log=None,print=None)
