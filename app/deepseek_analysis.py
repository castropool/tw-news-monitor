import json
import time
import logging
from datetime import datetime
from typing import Any
from pathlib import Path
from urllib.parse import urlparse

from . import ai_usage

logger = logging.getLogger(__name__)


def _normalize_effort(value: str | None) -> str | None:
    if value is None:
        return None
    norm = str(value).strip().lower()
    if not norm:
        return None
    if norm in ('disabled', 'none', 'off'):
        return 'disabled'
    if norm in ('low', 'medium', 'high', 'max'):
        return norm
    return None


def parse_json_content(content: str) -> dict:
    """Model output (optionally fenced) as a JSON object; raises JSONDecodeError."""
    content_clean = (content or '').strip()
    if content_clean.startswith('```'):
        content_clean = content_clean.split('\n', 1)[-1] if '\n' in content_clean else content_clean[3:]
        if content_clean.endswith('```'):
            content_clean = content_clean[:-3].strip()
    return json.loads(content_clean)


class DeepSeekClient:
    """The single entry point for model calls (OpenAI-compatible chat API).

    Each call is checked against the monthly AI budget first and logged to
    the usage ledger afterwards (see app/ai_usage.py).  ``task`` labels the
    ledger rows (e.g. ``summary``, ``translation``).
    """

    def __init__(self, api_key: str, base_url: str = 'https://api.deepseek.com',
                 model: str = 'deepseek-chat', timeout: int = 180, max_retries: int = 2,
                 task: str = 'unspecified', reasoning_effort: str | None = None):
        self.api_key = api_key
        self.base_url = base_url.rstrip('/')
        self.model = model
        self.timeout = timeout
        self.max_retries = max_retries
        self.task = task
        self.reasoning_effort = _normalize_effort(reasoning_effort)
        self._last_request: dict = {}
        self._last_content = ''
        self._responses: list = []

    @property
    def provider(self) -> str:
        host = urlparse(self.base_url).hostname or self.base_url
        return 'local-gateway' if host in ('127.0.0.1', 'localhost', '::1') else host

    def _is_gemini_endpoint(self) -> bool:
        return (
            'generativelanguage.googleapis.com' in self.base_url.lower()
            or self.model.lower().startswith(('gemini', 'models/gemini'))
        )

    def analyze(self, system_prompt: str, user_prompt: str) -> dict:
        cache_model = f'{self.model}:{self.reasoning_effort}' if self.reasoning_effort else self.model
        key = ai_usage.cache_key(cache_model, system_prompt, user_prompt) if ai_usage.cache_enabled() else None
        if key:
            cached = ai_usage.cache_get(key)
            if cached is not None:
                try:
                    result = parse_json_content(cached)
                except (json.JSONDecodeError, TypeError):
                    result = None
                if isinstance(result, dict):
                    ai_usage.record_call(task=self.task, provider=self.provider, model=self.model,
                                         status='cache_hit')
                    result.update(status='success', input_tokens=0, output_tokens=0, cached=True)
                    return result
        try:
            # Refuse a call that would itself cross the ceiling, not only once it is crossed.
            prompt_tokens = ai_usage.estimate_tokens(system_prompt + user_prompt)
            ai_usage.check_budget(
                pending_cost=ai_usage.estimate_cost(
                    self.model, prompt_tokens, min(prompt_tokens, ai_usage.MAX_OUTPUT_ESTIMATE)),
                provider=self.provider,
            )
        except ai_usage.BudgetExceeded as exc:
            logger.warning('AI call skipped (%s): %s', self.task, exc)
            ai_usage.record_call(task=self.task, provider=self.provider, model=self.model,
                                 status='blocked', error=str(exc))
            return {'status': 'error', 'error': 'budget_exceeded'}
        self._last_content = ''
        self._responses = []
        started = time.monotonic()
        result = self._analyze(system_prompt, user_prompt)
        # Charge every response that arrived (a reply whose JSON could not be
        # read, or one followed by a retry, was still billed by the endpoint).
        in_tokens = sum(r[0] for r in self._responses)
        out_tokens = sum(r[1] for r in self._responses)
        estimated = False
        if self._responses and not (in_tokens or out_tokens):
            prompt_tokens = ai_usage.estimate_tokens(system_prompt + user_prompt)
            in_tokens = prompt_tokens * len(self._responses)
            out_tokens = sum(ai_usage.estimate_tokens(r[2]) for r in self._responses)
            estimated = True
        ai_usage.record_call(
            task=self.task, provider=self.provider, model=self.model,
            status='success' if result.get('status') == 'success' else 'error',
            input_tokens=in_tokens, output_tokens=out_tokens, tokens_estimated=estimated,
            duration_ms=int((time.monotonic() - started) * 1000),
            error=None if result.get('status') == 'success' else str(result.get('error')),
        )
        if key and result.get('status') == 'success' and self._last_content:
            ai_usage.cache_put(key, self.model, self._last_content)
        return result

    def _analyze(self, system_prompt: str, user_prompt: str) -> dict:
        import httpx
        url = f'{self.base_url}/chat/completions'
        headers = {
            'Authorization': f'Bearer {self.api_key}',
            'Content-Type': 'application/json',
        }
        body: dict[str, Any] = {
            'model': self.model,
            'messages': [
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': user_prompt},
            ],
        }
        if self._is_gemini_endpoint():
            if self.reasoning_effort == 'disabled':
                body['reasoning_effort'] = 'none'
                body['temperature'] = 0.3
            elif self.reasoning_effort in ('low', 'medium', 'high', 'max'):
                body['reasoning_effort'] = 'high' if self.reasoning_effort == 'max' else self.reasoning_effort
            else:
                body['temperature'] = 0.3
        elif self.reasoning_effort == 'disabled':
            body['thinking'] = {'type': 'disabled'}
            body['temperature'] = 0.3
        elif self.reasoning_effort in ('low', 'medium', 'high', 'max'):
            body['thinking'] = {'type': 'enabled'}
            body['reasoning_effort'] = self.reasoning_effort
        else:
            body['temperature'] = 0.3
        for attempt in range(self.max_retries + 1):
            try:
                resp = httpx.post(url, headers=headers, json=body, timeout=self.timeout)
                if resp.status_code == 401:
                    logger.error('DeepSeek 401: invalid API key')
                    return {'status': 'error', 'error': 'unauthorized'}
                if resp.status_code == 403:
                    logger.error('DeepSeek 403: forbidden')
                    return {'status': 'error', 'error': 'forbidden'}
                if resp.status_code == 429:
                    wait = 2 ** (attempt + 1)
                    logger.warning('DeepSeek 429, retrying in %ds', wait)
                    time.sleep(wait)
                    continue
                if resp.status_code >= 500 and attempt < self.max_retries:
                    wait = 2 ** (attempt + 1)
                    logger.warning('DeepSeek %d, retrying in %ds', resp.status_code, wait)
                    time.sleep(wait)
                    continue
                if resp.status_code == 400:
                    logger.error('DeepSeek 400: %s', resp.text[:500])
                    return {'status': 'error', 'error': f'bad_request: {resp.text[:200]}'}
                resp.raise_for_status()
                data = resp.json()
                content = data['choices'][0]['message']['content']
                self._last_content = content or ''
                usage = data.get('usage', {})
                prompt_toks = int(usage.get('prompt_tokens') or 0)
                comp_toks = int(usage.get('completion_tokens') or 0)
                total_toks = int(usage.get('total_tokens') or 0)
                billed_out = max(comp_toks, total_toks - prompt_toks) if total_toks > 0 else comp_toks
                self._responses.append((prompt_toks, billed_out, content or ''))
                result = parse_json_content(content)
                result['status'] = 'success'
                result['input_tokens'] = prompt_toks
                result['output_tokens'] = billed_out
                return result
            except httpx.TimeoutException:
                logger.error('DeepSeek timeout')
                if attempt < self.max_retries:
                    time.sleep(2 ** (attempt + 1))
                    continue
                return {'status': 'error', 'error': 'timeout'}
            except json.JSONDecodeError:
                logger.error('DeepSeek JSON parse error')
                return {'status': 'error', 'error': 'json_parse'}
            except Exception as e:
                logger.error('DeepSeek error: %s', e)
                if attempt < self.max_retries:
                    time.sleep(2 ** (attempt + 1))
                    continue
                return {'status': 'error', 'error': str(e)}
        return {'status': 'error', 'error': 'max_retries_exceeded'}
