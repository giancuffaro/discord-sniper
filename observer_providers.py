"""Provider fallback for the observation-only reader and for screenshot reads.

Neither path ever sends an order. Both return a PROPOSED read that the normal
parser and guards then judge — AI confidence alone never authorizes an order.
"""
import json
import os
import time
import threading
import requests
import ai_reader

DEFAULT_MODELS = {'openai': 'gpt-5.4', 'gemini': 'gemini-3.1-flash-lite',
                  'muse': 'muse-spark-1.3'}
DEFAULT_ORDER = ('openai', 'gemini')
# THE LIVE READER LANES (9/14) — the one-message text reader and the screenshot
# reader. Same two providers, same keys, same cooldowns as the observer; their
# own order setting only so the live lanes can be steered without moving the
# measurement observer. They exist because BOTH lanes still hard-coded
# Anthropic, which has been billing-blocked since 9/13: on 9/14 that was 242
# "AI READ no call - ai: HTTP 400" lines and every screenshot read of the day.
# MUSE FIRST (12/6): Meta's Model API speaks the same Anthropic Messages shape
# the last-resort lane already builds, and it is the provider G is moving to.
# With no Muse key configured the lane records a missing_key attempt and falls
# through to OpenAI/Gemini exactly as before — adding the key is the only switch.
DEFAULT_READER_ORDER = ('muse', 'openai', 'gemini')

# Meta Model API (dev.meta.ai). Anthropic-compatible Messages endpoint, Bearer
# auth. Key: ai_provider_keys.muse in settings, or the MODEL_API_KEY env var.
MUSE_URL = 'https://api.meta.ai/v1/messages'
MUSE_API_VERSION = '2023-06-01'
# $ per 1M tokens (Meta list): input / cached input / output. Reasoning tokens
# bill as output. Used only to stamp an estimated _cost_usd on each read so the
# reader's spend is visible instead of unknown.
MUSE_PRICING = {'input': 4.00, 'cached': 0.20, 'output': 20.00}
_cooldown = {}
_lock = threading.Lock()

# KEEP-ALIVE (12/6 latency work): requests.post opens a fresh TCP+TLS
# connection per call — on a parse lane that fires per alert, the handshake
# can cost more than the model's first token. ONE shared Session with a
# pooled adapter (12/6 latency S2): the bridge serves each request on a
# fresh ThreadingHTTPServer thread, so a per-thread Session was recreated
# (and its connection discarded) on nearly every alert — keep-alive in
# name only. requests.Session.post is safe to share for stateless API
# calls; the pool is sized for the bridge's handful of concurrent lanes.
_SESSION = None
_SESSION_LOCK = threading.Lock()


def _session():
    global _SESSION
    if _SESSION is None:
        with _SESSION_LOCK:
            if _SESSION is None:
                sess = requests.Session()
                try:
                    from requests.adapters import HTTPAdapter
                    _ad = HTTPAdapter(pool_connections=4, pool_maxsize=8)
                    sess.mount('https://', _ad)
                    sess.mount('http://', _ad)
                except Exception:                         # noqa: BLE001
                    pass
                _SESSION = sess
    return _SESSION


def available(cfg):
    settings = cfg.get('context_observer') or {}
    keys = cfg.get('ai_provider_keys') or {}
    return bool(settings.get('enabled') and any(keys.get(p) for p in ('openai', 'gemini')))


def _key_for(provider, keys):
    """The key for one provider. Muse also accepts the MODEL_API_KEY env var
    (Meta's own convention), so the key can live outside settings.json."""
    key = (keys or {}).get(provider)
    if not key and provider == 'muse':
        key = os.environ.get('MODEL_API_KEY')
    return key


def providers_available(cfg):
    """A live lane can read as soon as ONE provider key exists. Deliberately not
    gated on context_observer.enabled: that switch governs the measurement
    observer, and turning measurement off must never blind the live readers."""
    keys = (cfg or {}).get('ai_provider_keys') or {}
    return any(_key_for(p, keys) for p in DEFAULT_READER_ORDER)


def request(provider, model, key, system, prompt, output_limit=1600, reasoning="low", timeout_seconds=30, images=None):
    """One call to one provider. `images` is [(media_type, base64), ...] for a
    screenshot read and None for text; everything else is identical, so the two
    lanes cannot drift apart."""
    if provider == 'openai':
        url = 'https://api.openai.com/v1/responses'
        headers = {'Authorization': 'Bearer ' + key}
        if images:
            content = [{'type': 'input_image',
                        'image_url': 'data:%s;base64,%s' % (mt, b64)}
                       for mt, b64 in images]
            content.append({'type': 'input_text', 'text': 'Return JSON.\n' + prompt})
            payload = [{'role': 'user', 'content': content}]
        else:
            payload = 'Return JSON.\n' + prompt
        body = {'model': model, 'instructions': system, 'input': payload,
                'max_output_tokens': output_limit, 'reasoning': {'effort': reasoning},
                'text': {'format': {'type': 'json_object'}}, 'store': False}
    elif provider == 'muse':
        # Anthropic-compatible Messages shape — the same body the Anthropic
        # last-resort lane builds, pointed at Meta. Image blocks use the
        # Anthropic base64 form; if the model refuses images the call errors
        # and the lane falls through to the vision-capable providers.
        url = MUSE_URL
        headers = {'Authorization': 'Bearer ' + key,
                   'content-type': 'application/json',
                   'anthropic-version': MUSE_API_VERSION}
        if images:
            content = [{'type': 'image',
                        'source': {'type': 'base64', 'media_type': mt,
                                   'data': b64}}
                       for mt, b64 in images]
            content.append({'type': 'text', 'text': prompt})
        else:
            content = prompt
        # PROMPT CACHE (12/6 latency S7): the system prompt is the static
        # prefix on every read; marking it cacheable lets the provider
        # reuse its prefill (and bill it at the cached rate). Shape is the
        # Anthropic cache_control block Meta's compatible endpoint accepts;
        # verify the hit rate in usage (cache_read_input_tokens) with a
        # live key — if Meta ignores it, nothing breaks.
        body = {'model': model, 'max_tokens': output_limit,
                'system': [{'type': 'text', 'text': system,
                            'cache_control': {'type': 'ephemeral'}}],
                'messages': [{'role': 'user', 'content': content}]}
    else:
        url = 'https://generativelanguage.googleapis.com/v1beta/models/' + model + ':generateContent'
        headers = {'x-goog-api-key': key}
        parts = [{'inline_data': {'mime_type': mt, 'data': b64}}
                 for mt, b64 in (images or [])]
        parts.append({'text': prompt})
        body = {'systemInstruction': {'parts': [{'text': system}]},
                'contents': [{'parts': parts}],
                'generationConfig': {'maxOutputTokens': output_limit, 'responseMimeType': 'application/json'}}
    try:
        r = _session().post(url, headers=headers, json=body, timeout=(5, timeout_seconds), allow_redirects=False)
        if not 200 <= r.status_code < 300:
            if provider == 'muse':
                # KEEP THE REASON, same lesson as the 9/8 vision sweep: a bare
                # "HTTP_402" cannot tell a billing block from a bad model id.
                why = ''
                try:
                    why = str(((r.json().get('error') or {}).get('message'))
                              or '')[:120]
                except Exception:                                   # noqa: BLE001
                    pass
                return {'_error': 'HTTP_%d%s' % (r.status_code,
                                                 (': ' + why) if why else '')}
            return {'_error': 'HTTP_%d' % r.status_code}
        data = r.json()
        if provider == 'openai':
            text = ''.join(c.get('text', '') for item in data.get('output', [])
                           for c in item.get('content', []) if c.get('type') == 'output_text')
            complete = data.get('status') == 'completed'
            usage = data.get('usage', {})
        elif provider == 'muse':
            text = ''.join(p.get('text', '') for p in data.get('content', [])
                           if isinstance(p, dict))
            complete = data.get('stop_reason') in ('end_turn', 'stop_sequence')
            usage = data.get('usage', {})
        else:
            candidates = data.get('candidates', [])
            text = ''.join(p.get('text', '') for c in candidates for p in c.get('content', {}).get('parts', []))
            complete = bool(candidates) and candidates[0].get('finishReason') == 'STOP'
            usage = data.get('usageMetadata', {})
        raw = ai_reader._extract_json(text)
        if not complete or not isinstance(raw, dict):
            return {'_error': 'incomplete_or_invalid_json'}
        raw.update(_provider=provider, _model=model, _usage=usage)
        # NORMALIZED USAGE (12/6 audit): Gemini's usageMetadata names its
        # counts promptTokenCount/candidatesTokenCount, so every token sum
        # downstream silently counted Gemini reads as 0. One shape for all.
        if provider == 'gemini':
            raw['_usage_norm'] = {
                'input_tokens': int(usage.get('promptTokenCount') or 0),
                'output_tokens': int(usage.get('candidatesTokenCount') or 0)}
        else:
            raw['_usage_norm'] = {
                'input_tokens': int(usage.get('input_tokens') or 0),
                'output_tokens': int(usage.get('output_tokens') or 0)}
        if provider == 'muse':
            raw['_cost_usd'] = _muse_cost_usd(usage)
        return raw
    except requests.Timeout:
        return {'_error': 'timeout'}
    except Exception:
        return {'_error': 'connection_or_response_error'}


def _muse_cost_usd(usage):
    """Estimated $ for one Muse call from its usage block, at Meta list
    prices. An estimate for visibility, never a billing record."""
    try:
        usage = usage or {}
        cached = int(usage.get('cache_read_input_tokens') or 0)
        fresh_in = max(int(usage.get('input_tokens') or 0) - cached, 0)
        out = int(usage.get('output_tokens') or 0)
        return round((fresh_in * MUSE_PRICING['input']
                      + cached * MUSE_PRICING['cached']
                      + out * MUSE_PRICING['output']) / 1_000_000, 6)
    except (TypeError, ValueError):
        return None


def _order(settings, field, default):
    configured = (settings.get(field) or default)
    order = tuple(p for p in configured if p in default)
    if len(order) != len(default) or set(order) != set(default):
        order = default
    return order


def _run(system, prompt, cfg, order, images, output_limit, budget_seconds=30):
    started = time.monotonic()
    settings = cfg.get('context_observer') or {}
    keys = cfg.get('ai_provider_keys') or {}
    models = (settings.get('vision_models') if images else settings.get('models')) or {}
    attempts = []
    for provider in order:
        key = _key_for(provider, keys)
        model = models.get(provider) or DEFAULT_MODELS[provider]
        if not key:
            attempts.append({'provider': provider, 'error': 'missing_key'})
            continue
        # TOTAL BUDGET (12/6 latency work): serial fallthrough used to burn
        # each provider's full 30s timeout in turn (~98s worst case with the
        # Anthropic lane behind it). The lane now has one clock: a provider
        # gets what is left of the budget, and when the budget is spent the
        # lane stops instead of starting another half-minute wait.
        remaining = budget_seconds - (time.monotonic() - started)
        if remaining <= 2:
            attempts.append({'provider': provider, 'error': 'budget_spent'})
            continue
        # Cooldown keyed by lane too: a vision-shaped 400 (images refused)
        # must not park the same provider's TEXT reads for 15 minutes.
        cool_key = (provider, model, bool(images))
        with _lock:
            cooling = _cooldown.get(cool_key, 0) > time.monotonic()
        if cooling:
            attempts.append({'provider': provider, 'error': 'cooldown'})
            continue
        # Muse reasons before it answers and reasoning bills as output; a
        # 400-token cap can truncate the JSON and silently fall through on
        # every call. Floor its text budget at 800 (verify with a live key).
        limit = max(output_limit, 800) if provider == 'muse' else output_limit
        # PER-PROVIDER SUB-CAP (12/6 latency S3): one hanging provider must
        # not burn the whole lane budget before fallthrough gets a turn.
        # Text reads cap at 10s per provider (a parse that needs longer is
        # a hung call, not a slow one); vision/observer lanes cap at 20s.
        _cap = 10 if budget_seconds <= 30 else 20
        if images:
            result = request(provider, model, key, system, prompt,
                             output_limit=limit, images=images,
                             timeout_seconds=min(_cap, remaining))
        else:
            result = request(provider, model, key, system, prompt,
                             output_limit=limit,
                             timeout_seconds=min(_cap, remaining))
        error = result.get('_error')
        attempts.append({'provider': provider, 'model': model, 'error': error})
        if not error:
            result['_attempts'] = attempts
            return result, round((time.monotonic() - started) * 1000)
        with _lock:
            # Avoid repeatedly charging/timeouting on an unavailable provider.
            # startswith, not equality: Muse errors carry the API's reason
            # after the code ("HTTP_402: ...") and must still park long.
            _cooldown[cool_key] = time.monotonic() + (900 if str(error).startswith(('HTTP_400','HTTP_401','HTTP_402','HTTP_403')) else 60)
    return {'_error': 'all_providers_unavailable', '_attempts': attempts}, round((time.monotonic() - started) * 1000)


def read(system, prompt, cfg):
    settings = cfg.get('context_observer') or {}
    if not available(cfg):
        return {'_error': 'observer_disabled_or_missing_keys'}, 0
    return _run(system, prompt, cfg,
                _order(settings, 'provider_order', DEFAULT_ORDER), None, 1600,
                budget_seconds=60)


def read_signal(system, prompt, cfg, output_limit=400):
    """ONE message read for the live reader lane. Same keys, same order and the
    same cooldown map as the observer — not gated on the observer's own switch,
    because measurement being off must never stop the live reader reading."""
    settings = cfg.get('context_observer') or {}
    if not providers_available(cfg):
        return {'_error': 'no_provider_key'}, 0
    return _run(system, prompt, cfg,
                _order(settings, 'reader_provider_order', DEFAULT_READER_ORDER),
                None, output_limit)


def read_image(system, prompt, images, cfg, output_limit=900):
    """A screenshot read, through the same keys, order and cooldowns as the
    text lanes. `images` is [(media_type, base64), ...]."""
    settings = cfg.get('context_observer') or {}
    if not providers_available(cfg):
        return {'_error': 'no_provider_key'}, 0
    if not images:
        return {'_error': 'no_image'}, 0
    return _run(system, prompt, cfg,
                _order(settings, 'reader_provider_order', DEFAULT_READER_ORDER),
                list(images), output_limit, budget_seconds=45)
