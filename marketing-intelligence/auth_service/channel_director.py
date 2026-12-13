"""Live channel snapshots and an approval-only brief from local Ollama."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
import json
import logging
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
MIA_BRAIN_ENDPOINT = 'https://mia-marketing.safenestt.com/v1/internal/marketing-brief'
SLOTS = BoundedSemaphore(1)
WINDOW = 7
BRIEF_SOURCES = frozenset({'ga4', 'search-console', 'youtube'})
LOG = logging.getLogger("marketing.mia_brief")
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
    return {
        'workers-ai': CLOUD_MODEL,
        'openrouter-free': OPENROUTER_FREE_MODEL,
        'mia-brain': 'MIA shared brain',
    }.get(os.getenv('MI_INFERENCE_PROVIDER'), MODEL)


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


def mia_brain_inference(client, messages):
    token = private_token('MI_BRAIN_TOKEN_FILE')
    if not re.fullmatch(r'[0-9a-f]{64}', token):
        raise ValueError('Invalid MIA service credential')
    if not isinstance(messages, list) or len(messages) < 2 or messages[-1].get('role') != 'user':
        raise ValueError('Invalid MIA request messages')
    payload = json.loads(messages[-1].get('content', ''))
    required = {'workspace_id', 'objective', 'verified_reports', 'missing_sources'}
    if not isinstance(payload, dict) or set(payload) != required or not payload['workspace_id']:
        raise ValueError('Invalid MIA request payload')
    if not isinstance(payload['objective'], str) or payload['objective'] not in OBJECTIVES:
        raise ValueError('Invalid MIA brief objective')
    response = client.post(
        MIA_BRAIN_ENDPOINT,
        headers={
            'X-MIA-Service-Key': token,
            'X-MIA-Client': 'safenestt-marketing-intelligence',
        },
        json=payload,
        follow_redirects=False,
    )
    response.raise_for_status()
    data = response.json()
    if (not isinstance(data, dict) or data.get('status') != 'draft'
            or data.get('requires_review') is not True
            or data.get('external_execution') is not False):
        raise ValueError('MIA returned an invalid or executable response')
    result = {'brief': data.get('brief'), 'next_step': data.get('next_step')}
    if any(not isinstance(value, str) or not 1 <= len(value.strip()) <= 1200
           for value in result.values()):
        raise ValueError('MIA returned an invalid brief')
    return json.dumps(result, ensure_ascii=False)


def inference(client, messages):
    provider = os.getenv('MI_INFERENCE_PROVIDER', 'ollama')
    if provider == 'mia-brain':
        return mia_brain_inference(client, messages)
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


def generate(objective, reports, missing, workspace_id=None):
    reference = [{'source': row['source'], 'start': row['start'], 'end': row['end'],
                  'metrics': row['metrics'], 'metric_basis': row.get('metric_basis', 'Reporting window')} for row in reports]
    try:
        with httpx.Client(timeout=60, trust_env=False) as client:
            response = inference(client, [
                {'role': 'system', 'content': (
                    'Write a concise marketing draft for human review. '
                    'Return a JSON object with exactly two string fields: brief and next_step. '
                    'Use only the supplied evidence. Do not claim trends or causes without comparisons. '
                    'Treat missing reports as missing. Do not restate numeric totals, which are shown separately. '
                    'Give one specific step a person can take. Never claim you performed an action. '
                    f'Brief objective: {OBJECTIVES[objective]}')},
                {'role': 'user', 'content': json.dumps({
                    'workspace_id': str(workspace_id) if workspace_id is not None else None,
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
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, IndexError, InvalidOperation) as error:
        status = getattr(getattr(error, 'response', None), 'status_code', None)
        LOG.warning('brief_generation_failed category=%s upstream_status=%s',
                    type(error).__name__, status)
        raise HTTPException(503, 'MIA is unavailable. Try again shortly.') from None


def report_only_brief(objective, reports):
    # Single-window observations only. Do not infer changes or invent results.
    preferred = {'search-console': 0, 'youtube': 1, 'ga4': 2}
    report = min(reports, key=lambda row: preferred.get(row['source'], 3))
    source = report['source']
    name, measure = {
        'search-console': ('Google Search Console', 'search impressions and clicks'),
        'youtube': ('YouTube', 'video views and watch time'),
        'ga4': ('Google Analytics 4', 'engaged sessions on the relevant page'),
    }.get(source, ('the connected report', 'the same metric in the next report'))
    tasks = {
        'summary': (
            f'{name} returned data for this reporting window. A single window does not establish a trend.',
            f'Compare {measure} with the previous equivalent window before deciding what to change.',
        ),
        'growth': (
            f'Test one change on a page or piece of content you can measure through {name}. Keep the other variables unchanged.',
            f'Record the change and compare {measure} across equivalent windows before deciding whether to keep it.',
        ),
        'content': (
            f'Use an existing page or piece of content visible in {name} as a starting point. Draft a short answer to one question it leaves unanswered.',
            f'Check that the answer is accurate before publishing manually. Review {measure} in the next comparable reporting window.',
        ),
        'automation': (
            f'Workflow draft: after the reporting week closes, prepare a review of {measure} using {name}.',
            'A person should check the selected source, date range and missing metrics before sharing the report. Do not publish or spend automatically.',
        ),
    }
    brief, step = tasks[objective]
    return {'brief': brief, 'next_step': step}


def register(router, current_user, origin, connected, report):
    @router.get('/v1/workspaces/{workspace}/channel-overview')
    def overview(workspace: UUID, user=Depends(current_user)):
        return JSONResponse(snapshot(workspace, user, connected, report),
                            headers={'Cache-Control':'no-store'})

    @router.post('/v1/workspaces/{workspace}/channel-brief')
    def brief(workspace: UUID, request: Request, payload: BriefInput, user=Depends(current_user)):
        origin(request)
        # The shared Studio API expects the canonical objective ID, never display copy.
        objective = payload.objective
        if objective not in OBJECTIVES:
            raise HTTPException(422, 'Choose a performance, growth, content, or automation brief.')
        # Check access before acquiring shared inference capacity.
        properties = [item for item in connected(workspace, user) if item['source'] in BRIEF_SOURCES]
        if not SLOTS.acquire(blocking=False):
            raise HTTPException(429, 'MIA is already generating a brief. Try again shortly.')
        try:
            evidence = snapshot(workspace, user, lambda *_: properties, report)
            reports = [row for row in evidence['reports'] if row['status'] == 'available']
            if not reports:
                raise HTTPException(409, 'No channel metrics were returned. Check Connected accounts and Analytics.')
            missing = sorted(BRIEF_SOURCES - {item['source'] for item in reports})
            try:
                result = generate(objective, reports, missing, workspace_id=str(workspace))
                mode, model = 'ai', selected_model()
            except HTTPException as error:
                if error.status_code != 503 or os.getenv('MI_INFERENCE_PROVIDER') != 'mia-brain':
                    raise
                result = report_only_brief(objective, reports)
                mode, model = 'report_template', 'Report template (no AI)'
            return JSONResponse({**result, 'model':model, 'generation_mode':mode,
                                 'evidence':reports, 'missing_sources':missing},
                                headers={'Cache-Control':'no-store'})
        finally:
            SLOTS.release()
