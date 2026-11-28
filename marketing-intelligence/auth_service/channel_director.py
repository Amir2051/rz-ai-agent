"""Live channel snapshots and an approval-only brief from local Ollama."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
import stat
from threading import BoundedSemaphore
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse
import httpx
from pydantic import BaseModel, ConfigDict, Field

MODEL = 'qwen2.5:3b'
CLOUD_MODEL = '@cf/meta/llama-3.1-8b-instruct'
OPENROUTER_FREE_MODEL = 'particle-ai/particle-1:free'
OPENROUTER_CHAT = 'https://openrouter.ai/api/v1/chat/completions'
OLLAMA = 'http://127.0.0.1:11434/api/chat'
SLOTS = BoundedSemaphore(1)
WINDOW = 7
OBJECTIVES = {
    'summary': 'Summarize performance and identify a useful follow-up.',
    'growth': 'Suggest a growth experiment for an available channel, with a way to measure it.',
    'content': 'Suggest one draft content idea for an available channel and how to measure it.',
    'automation': (
        'Propose one workflow for an available channel: prepare a report, review performance, or prepare a draft. '
        'Describe what would trigger it, what it would produce, and what a person should check before using it. '
        'Do not propose automatic publishing, messages, or spending.'
    ),
}
SCHEMA = {
    'type': 'object',
    'properties': {
        'brief': {'type': 'string'},
        'next_step': {'type': 'string'},
    },
    'required': ['brief', 'next_step'],
    'additionalProperties': False,
}


class BriefInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    objective: str = Field(default='summary', max_length=20)


def snapshot(workspace, user, connected, report):
    properties = connected(workspace, user)
    # Keep provider workloads bounded. The analytics view has each individual property.
    ordered = sorted(properties, key=lambda item: 'safenestt' not in item['name'].lower())
    channels = {}
    for item in ordered:
        channels.setdefault(item['source'], item)

    def fetch(item):
        try:
            value = report(workspace, item['source'], item['id'], days=WINDOW, user=user)
        except HTTPException as error:
            if error.status_code not in (502, 503):
                raise
            return {**item, 'status': 'unavailable',
                    'detail': error.detail if error.detail in ('reconnect', 'api-disabled', 'permission') else 'provider'}
        return {**item, **value, 'status': 'available' if value['metrics'] else 'empty'}

    with ThreadPoolExecutor(max_workers=3) as executor:
        reports = list(executor.map(fetch, channels.values()))
    return {'reports': reports, 'properties': len(properties), 'days': WINDOW}


def selected_model():
    return {'workers-ai': CLOUD_MODEL, 'openrouter-free': OPENROUTER_FREE_MODEL}.get(
        os.getenv('MI_INFERENCE_PROVIDER'), MODEL)


def private_token(key):
    token_path = Path(os.environ[key])
    if not token_path.is_absolute():
        raise ValueError('Token path must be absolute')
    descriptor = os.open(token_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor) as secret:
        mode = os.fstat(secret.fileno())
        if (not stat.S_ISREG(mode.st_mode) or stat.S_IMODE(mode.st_mode) != 0o600
                or mode.st_uid != os.getuid()):
            raise ValueError('Inference token is not private')
        return secret.read(512).strip()


def openrouter_inference(client, messages):
    token = private_token('MI_OPENROUTER_TOKEN_FILE')
    if not re.fullmatch('sk-or-v1-[A-Za-z0-9_-]{32,160}', token):
        raise ValueError('Invalid OpenRouter token')
    response = client.post(OPENROUTER_CHAT, headers={'Authorization': 'Bearer '+token}, json={
        'model': OPENROUTER_FREE_MODEL,
        'messages': messages,
        'max_tokens': 700,
        'temperature': 0,
        'response_format': {'type': 'json_object'},
        'provider': {
            'data_collection': 'allow',
            'max_price': {'prompt': 0, 'completion': 0, 'request': 0},
            'require_parameters': True,
        },
    })
    response.raise_for_status()
    data = response.json()
    charge = data.get('usage', {}).get('cost')
    if data.get('error') or charge is None or Decimal(str(charge)) != 0:
        raise ValueError('Free inference could not be verified')
    return data['choices'][0]['message']['content']


def inference(client, messages):
    provider = os.getenv('MI_INFERENCE_PROVIDER', 'ollama')
    if provider == 'ollama':
        response = client.post(OLLAMA, json={
            'model': MODEL, 'stream': False, 'format': SCHEMA, 'keep_alive': 0,
            'options': {'temperature': 0, 'num_ctx': 2048, 'num_predict': 280},
            'messages': messages,
        })
        response.raise_for_status()
        return response.json()['message']['content']
    if provider == 'openrouter-free':
        return openrouter_inference(client, messages)
    if provider != 'workers-ai':
        raise ValueError('Unknown inference provider')
    account = os.getenv('MI_WORKERS_AI_ACCOUNT', '')
    if not re.fullmatch('[0-9a-f]{32}', account):
        raise ValueError('Invalid Workers AI settings')
    token = private_token('MI_WORKERS_AI_TOKEN_FILE')
    if not re.fullmatch('[A-Za-z0-9_-]{20,200}', token):
        raise ValueError('Invalid Workers AI token')
    response = client.post(
        f'https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/{CLOUD_MODEL}',
        headers={'Authorization': 'Bearer '+token},
        json={'messages': messages, 'temperature': 0, 'max_tokens': 280,
              'response_format': {'type': 'json_schema', 'json_schema': SCHEMA}},
    )
    response.raise_for_status()
    data = response.json()
    if data.get('success') is not True:
        raise ValueError('Workers AI inference did not succeed')
    return data['result']['response']


def generate(objective, reports, missing):
    reference = [{'source': row['source'], 'start': row['start'], 'end': row['end'],
                  'metrics': row['metrics'], 'metric_basis': row.get('metric_basis', 'Reporting window')} for row in reports]
    try:
        with httpx.Client(timeout=45, trust_env=False) as client:
            response = inference(client, [
                {'role': 'system', 'content': (
                    'Write a concise marketing draft for human review. '
                    'Return a JSON object with exactly two string fields: brief and next_step. '
                    'Use only the supplied evidence. Do not claim trends or causes without comparisons. '
                    'Treat missing reports as missing. Do not restate numeric totals, which are shown separately. '
                    'Give one specific step a person can take. Never claim you performed an action.')},
                {'role': 'user', 'content': json.dumps({
                    'objective': objective, 'verified_reports': reference, 'missing_sources': missing,
                })},
            ])
            output = json.loads(response) if isinstance(response, str) else response
        if not isinstance(output, dict) or set(output) != {'brief', 'next_step'}:
            raise ValueError
        for value in output.values():
            if not isinstance(value, str) or not 1 <= len(value.strip()) <= 1200:
                raise ValueError
        return output
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, IndexError, InvalidOperation):
        raise HTTPException(503, 'MIA is unavailable. Try again shortly.') from None


def register(router, current_user, origin, connected, report):
    @router.get('/v1/workspaces/{workspace}/channel-overview')
    def overview(workspace: UUID, user=Depends(current_user)):
        return JSONResponse(snapshot(workspace, user, connected, report),
                            headers={'Cache-Control':'no-store'})

    @router.post('/v1/workspaces/{workspace}/channel-brief')
    def brief(workspace: UUID, request: Request, payload: BriefInput, user=Depends(current_user)):
        origin(request)
        objective = OBJECTIVES.get(payload.objective)
        if not objective:
            raise HTTPException(422, 'Choose a performance, growth, content, or automation brief.')
        # Check access before acquiring shared inference capacity.
        properties = connected(workspace, user)
        if not SLOTS.acquire(blocking=False):
            raise HTTPException(429, 'MIA is already generating a brief. Try again shortly.')
        try:
            evidence = snapshot(workspace, user, lambda *_: properties, report)
            reports = [row for row in evidence['reports'] if row['status'] == 'available']
            if not reports:
                raise HTTPException(409, 'No channel metrics were returned. Check Connected accounts and Analytics.')
            missing = sorted({'ga4', 'search-console', 'youtube'} - {item['source'] for item in reports})
            result = generate(objective, reports, missing)
            return JSONResponse({**result, 'model':selected_model(), 'evidence':reports, 'missing_sources':missing},
                                headers={'Cache-Control':'no-store'})
        finally:
            SLOTS.release()
