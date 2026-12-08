"""Replay production parser and contextual AI over retained live room posts.

Read-only: writes local measurement files, never calls the order endpoint.
Run `python reader_measure.py --prepare`, then `--ai-all`, then `--report`.
The AI pass resumes from its JSONL output after interruption.
"""
import argparse
import copy
import csv
import json
import os
import random
import re
import subprocess
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime
from zoneinfo import ZoneInfo

import context_reader
import ai_reader

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "local-reader-measure")
PREPARED = os.path.join(OUT, "corpus.jsonl")
AI_OUT = os.path.join(OUT, "ai-context.jsonl")
QUEUE = os.path.join(OUT, "disagreements.csv")
SUMMARY = os.path.join(OUT, "summary.json")


def expiry_key(value):
    """Comparison only: equivalent explicit dates, without inventing a year.

    Numeric room dates use the existing US month/day convention. Unknown and
    relative expressions remain literal; absent dates never match known ones.
    """
    raw = str(value or '').strip().casefold()
    text = re.sub(r'(?<=\d)(?:st|nd|rd|th)\b', '', raw)
    text = re.sub(r'[,\s]+', ' ', text).strip()
    months = {name: i for i, names in enumerate([
        ('jan','january'),('feb','february'),('mar','march'),('apr','april'),
        ('may',),('jun','june'),('jul','july'),('aug','august'),
        ('sep','sept','september'),('oct','october'),('nov','november'),
        ('dec','december')], 1) for name in names}
    numeric = re.fullmatch(r'(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?',text)
    iso = re.fullmatch(r'(\d{4})-(\d{2})-(\d{2})',text)
    named = re.fullmatch(r'([a-z]+)\.? (\d{1,2})(?: (\d{2}|\d{4}))?',text)
    reversed_name = re.fullmatch(r'(\d{1,2}) ([a-z]+)\.?(?: (\d{2}|\d{4}))?',text)
    if iso:
        year, month, day = map(int,iso.groups())
    elif numeric:
        month,day = map(int,numeric.groups()[:2]);year = numeric[3]
    elif named and named[1] in months:
        month,day,year = months[named[1]],int(named[2]),named[3]
    elif reversed_name and reversed_name[2] in months:
        month,day,year = months[reversed_name[2]],int(reversed_name[1]),reversed_name[3]
    else:
        return ('literal', raw)
    if year is not None:
        year = int(year)
        if year < 100:
            year += 2000
    try:
        datetime(year or 2000,month,day)
    except ValueError:
        return ('literal',raw)
    return ('date',year,month,day)


def comparison_category(p, an, raw, grade):
    """Keep schema gaps and conversion losses out of parser-bug categories."""
    pa, aa = p.get('action') or 'NONE', an.get('action') or 'NONE'
    ra = str(raw.get('action') or 'NONE').upper()
    if pa in ('PREPARE', 'STOPMOVE', 'RETRACT'):
        return 'action_schema_review'
    if 'resting order' in p.get('why', ''):
        return 'execution_policy_review'
    if not grade.get('ok') and ra != 'NONE':
        return 'ai_invalid_candidate'
    if grade.get('ok') and aa == 'NONE':
        return 'ai_unparsed_candidate'
    if pa == 'NONE' and aa != 'NONE':
        return 'potential_missed_alert'
    if pa != 'NONE' and aa == 'NONE':
        return 'potential_false_alert'
    if pa != aa:
        return 'potential_wrong_action'
    if pa == 'NONE':
        return 'agreement'
    # Exit canonicalization deliberately drops contract/price fields. Report
    # that loss instead of alleging a different contract without evidence.
    for field in ('strike','side','expiry'):
        if pa in ('TRIM','CLOSE') and p.get(field) and not an.get(field):
            return 'conversion_field_loss'
    identity = lambda s: (str(s.get('symbol') or '').upper(), s.get('strike'),
                          str(s.get('side') or '').upper(), expiry_key(s.get('expiry')))
    if identity(p) != identity(an):
        return 'potential_wrong_contract'
    if p.get('direction') != an.get('direction'):
        return 'potential_wrong_direction'
    if pa in ('OPEN','ADD') and p.get('limit') != an.get('limit'):
        return 'price_field_review'  # average/trigger/fill semantics need source review
    if p.get('qty') is not None and raw.get('qty') is not None and p['qty'] != raw['qty']:
        return 'quantity_field_review'
    return 'agreement'


def jsonl(path):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def corpus():
    """Match parser_gate.js's retained, non-history corpus and dedup key."""
    proc = subprocess.run(["node", os.path.join(HERE, "reader_corpus.js")],
                          capture_output=True, timeout=120, check=True)
    rows = json.loads(proc.stdout)
    for r in rows:
        dt = datetime.strptime(r["at"], "%Y-%m-%d %H:%M:%S")
        r["postedAt"] = int(dt.replace(tzinfo=ZoneInfo("America/New_York"))
                            .timestamp() * 1000)
    rows.sort(key=lambda r: (r["postedAt"], r["channelId"], r["seq"]))
    return rows


def prepare(include_history=False, since=None, until=None):
    os.makedirs(OUT, exist_ok=True)
    if os.path.exists(AI_OUT) and os.path.getsize(AI_OUT):
        raise RuntimeError('This corpus already has AI results; use a new output directory for changed inputs')
    coverage = None
    if include_history:
        import reader_history
        rows, coverage = reader_history.load(HERE, since, until)
    else:
        rows = corpus()
    recent = defaultdict(lambda: deque(maxlen=context_reader.MAX_CONTEXT))
    for r in rows:
        prior = [dict(p) for p in recent[r["channelId"]]
                 if 0 <= r["postedAt"] - p["postedAt"] <= context_reader.CONTEXT_MS]
        r["prior"] = prior[-context_reader.MAX_CONTEXT:]
        recent[r["channelId"]].append({k: r[k] for k in
                                       ("id", "author", "postedAt", "text")})
    for start in range(0, len(rows), 500):
        batch = rows[start:start + 500]
        proc = subprocess.run(["node", os.path.join(HERE, "reader_parse.js")],
                              input=json.dumps([{"text": r["text"],
                                                 "channelId": r["channelId"]}
                                                for r in batch]).encode("utf-8"),
                              capture_output=True, timeout=120, check=True)
        signals = json.loads(proc.stdout)
        for r, sig in zip(batch, signals):
            r["parser"] = sig
    with open(PREPARED + '.tmp', "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(PREPARED + '.tmp', PREPARED)
    if coverage is not None:
        with open(os.path.join(OUT, 'coverage.json'), 'w', encoding='utf-8') as f:
            json.dump(coverage, f, indent=2, ensure_ascii=False)
        lines = ['# Channel history coverage', '',
                 'Requested dates: %s through %s (Eastern).' % (since or 'all', until or 'latest'),
                 'All configured channels are included regardless of their trading switch.',
                 'These are local exports only. Remote retrieval and continuous date coverage are unverified.',
                 'Message counts are source records, not confirmed alerts or broker trades.', '',
                 '| Channel | Trading setting | Retained messages | First retained | Last retained |',
                 '|---|---|---:|---|---|']
        for c in sorted(coverage['channels'], key=lambda c: (c['state']=='historical_only', c['room'])):
            label = c['room'].replace('|', '/') + ' (' + c['channelId'] + ')'
            lines.append('| %s | %s | %s | %s | %s |' %
                         (label, c['state'], c['messages'], c['first'] or 'missing', c['last'] or 'missing'))
        with open(os.path.join(OUT, 'coverage.md'), 'w', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')
    actions = sum(bool((r["parser"] or {}).get("action")) for r in rows)
    print(json.dumps({"prepared": len(rows), "rooms": len(recent),
                      "parser_actions": actions, "file": PREPARED}))


def _one(r, cfg, allowed):
    raw, ms = context_reader.read(r, r["prior"], allowed, cfg)
    try:
        grade = context_reader.assess(r, r["prior"], raw, allowed)
    except Exception as exc:
        grade = {"ok": False, "why": "assessment failed: %s" % str(exc)[:100],
                 "read": None, "eligible_prior_ids": []}
    return {"id": r["id"], "ai_raw": raw, "ai": grade,
            "model_ms": ms, "finishedAt": datetime.now().isoformat()}


def reuse_results(source_dir, cfg, allowed):
    """Reuse only identical model inputs; remap evidence IDs and reassess."""
    def signature(row):
        current = dict(row, id='current')
        prior = [dict(p, id='prior-%d' % i) for i, p in enumerate(row['prior'])]
        return (row['channelId'], context_reader.prompt_for(current, prior, allowed))
    old_rows = {r['id']: r for r in jsonl(os.path.join(source_dir, 'corpus.jsonl'))}
    old_results = {r['id']: r for r in jsonl(os.path.join(source_dir, 'ai-context.jsonl'))}
    model = (cfg.get('execution', {}).get('ai_reader', {}).get('shadow_model')
             or context_reader.SHADOW_MODEL)
    cached = {}
    for key, result in old_results.items():
        raw = result.get('ai_raw') or {}
        if key in old_rows and raw.get('_model') == model and not raw.get('_error'):
            cached[signature(old_rows[key])] = (old_rows[key], result)
    done = {r['id'] for r in jsonl(AI_OUT)}
    reused = 0
    with open(AI_OUT, 'a', encoding='utf-8') as f:
        for row in jsonl(PREPARED):
            match = cached.get(signature(row))
            if row['id'] in done or not match:
                continue
            old, result = match
            mapping = {old['id']: row['id']}
            mapping.update({a['id']: b['id'] for a, b in zip(old['prior'], row['prior'])})
            raw = copy.deepcopy(result['ai_raw'])
            if isinstance(raw.get('supporting_ids'), list):
                raw['supporting_ids'] = [mapping.get(v, v) for v in raw['supporting_ids']]
            grade = context_reader.assess(row, row['prior'], raw, allowed)
            f.write(json.dumps(dict(result, id=row['id'], ai_raw=raw, ai=grade,
                                    reused_from=source_dir, reused_id=old['id']),
                               ensure_ascii=False) + '\n')
            reused += 1
    return reused


def ai_all(limit=None, workers=2, sample=False, reuse_from=None, max_requests=100):
    if os.path.exists(os.path.join(HERE, "local-reader-measure", "AI-PAUSED")):
        raise RuntimeError("Contextual AI is paused; no requests made")
    if not os.path.exists(PREPARED):
        prepare()
    with open(os.path.join(HERE, "settings.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    if not context_reader.ai_reader.available(cfg):
        raise RuntimeError("AI key unavailable; no replay calls made")
    allowed = cfg.get("allowed_symbols", []) or []
    if reuse_from:
        print(json.dumps({'reused_identical_contexts': reuse_results(reuse_from, cfg, allowed)}), flush=True)
    done = {r["id"] for r in jsonl(AI_OUT) if not (r.get("ai_raw") or {}).get("_error")}
    todo = [r for r in jsonl(PREPARED) if r["id"] not in done]
    if sample:
        # A reproducible pilot across recent parser actions, plausible misses,
        # and ordinary chatter. This is not a substitute for --ai-all.
        pool = [r for r in todo if r["at"] >= "2026-08-18"]
        actions = [r for r in pool if (r.get("parser") or {}).get("action")]
        candidates = [r for r in pool if not (r.get("parser") or {}).get("action")
                      and any(w in r["text"].lower() for w in
                              ("fill", "entry", "bought", "calls", "puts", " in "))
                      and any(ch.isdigit() for ch in r["text"])]
        candidate_ids = {r["id"] for r in candidates}
        chatter = [r for r in pool if not (r.get("parser") or {}).get("action")
                   and r["id"] not in candidate_ids]
        rng = random.Random(20260912)
        n = limit or 60
        todo = []
        for group, quota in ((actions, n // 3), (candidates, n // 3),
                             (chatter, n - 2 * (n // 3))):
            todo.extend(rng.sample(group, min(quota, len(group))))
    elif limit is not None:
        todo = todo[:limit]
    todo = todo[:max_requests]
    print(json.dumps({"total": sum(1 for _ in jsonl(PREPARED)),
                      "already_done": len(done), "this_run": len(todo),
                      "workers": workers}), flush=True)
    if not todo:
        return
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {}
        remaining = iter(todo)
        stopped = False
        completed = 0
        with open(AI_OUT, "a", encoding="utf-8") as f:
            while True:
                while not stopped and len(pending) < workers:
                    row = next(remaining, None)
                    if row is None:
                        break
                    pending[pool.submit(_one, row, cfg, allowed)] = row['id']
                if not pending:
                    break
                ready, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in ready:
                    key = pending.pop(future)
                    try:
                        result = future.result()
                    except Exception:
                        result = {'id': key, 'ai_raw': {'_error': 'worker_exception'}, 'ai': {}, 'model_ms': 0}
                    f.write(json.dumps(result, ensure_ascii=False) + "\n")
                    f.flush()
                    completed += 1
                    error = (result.get('ai_raw') or {}).get('_error')
                    if error:
                        stopped = True
                        print(json.dumps({'stopped_on_error': error, 'completed_this_run': completed}), flush=True)
                    if completed % 50 == 0:
                        print(json.dumps({'completed_this_run': completed}), flush=True)
        print(json.dumps({'completed_this_run': completed, 'stopped_on_error': stopped,
                          'request_cap': max_requests}), flush=True)


def report():
    base = {r["id"]: r for r in jsonl(PREPARED)}
    ai = {r["id"]: r for r in jsonl(AI_OUT)}
    counts = defaultdict(int)
    safety_counts = defaultdict(int)
    latencies = []
    review = []
    input_tokens = output_tokens = 0
    prior_labels = {}
    for label_path in (os.path.join(OUT, "pilot-v1-disagreements.csv"), QUEUE):
        if os.path.exists(label_path):
            with open(label_path, encoding="utf-8", newline="") as f:
                prior_labels.update({r["id"]: (r.get("manual_label", ""),
                                               r.get("manual_note", ""))
                                     for r in csv.DictReader(f)})
    eligible = [(key, r, (ai[key].get("ai") or {}).get("read"))
                for key, r in base.items() if key in ai
                and (ai[key].get("ai") or {}).get("read")]
    normalized = {}
    for start in range(0, len(eligible), 500):
        batch = eligible[start:start + 500]
        payload = [{"text": ai_reader.canonical(read),
                    "channelId": row["channelId"]}
                   for _, row, read in batch]
        proc = subprocess.run(["node", os.path.join(HERE, "reader_parse.js")],
                              input=json.dumps(payload).encode("utf-8"),
                              capture_output=True, timeout=120, check=True)
        for (key, _, _), parsed in zip(batch, json.loads(proc.stdout)):
            normalized[key] = parsed
    for key, r in base.items():
        p = r.get("parser") or {}
        a = ai.get(key)
        if not a:
            counts["not_run"] += 1
            continue
        if (a.get("ai_raw") or {}).get("_error"):
            counts["ai_error"] += 1
            continue
        usage = ((a.get("ai_raw") or {}).get("_usage_norm")
                 or (a.get("ai_raw") or {}).get("_usage") or {})
        if not a.get('reused_from'):
            input_tokens += int(usage.get("input_tokens")
                                or usage.get("promptTokenCount") or 0)
            output_tokens += int(usage.get("output_tokens")
                                 or usage.get("candidatesTokenCount") or 0)
            latencies.append(a.get("model_ms") or 0)
        ag = a.get("ai") or {}
        flags = context_reader.safety_flags(r, r["prior"], a.get("ai_raw") or {})
        for flag in flags:
            safety_counts[flag] += 1
        ar = ag.get("read") or {}
        an = normalized.get(key) or {}
        pa, aa = p.get("action") or "NONE", an.get("action") or "NONE"
        raw_action = str((a.get("ai_raw") or {}).get("action") or "NONE").upper()
        category = comparison_category(p, an, a.get('ai_raw') or {}, ag)
        if category == "agreement" and flags:
            category = "ai_field_review"
        counts[category] += 1
        if category != "agreement":
            label, note = prior_labels.get(key, ("", ""))
            review.append({"id": key, "category": category,
                           "manual_label": label, "manual_note": note,
                           "ai_safety_flags": ";".join(flags),
                           "room": r["room"], "at": r["at"],
                           "author": r["author"], "text": r["text"],
                           "context": json.dumps(r["prior"], ensure_ascii=False),
                           "parser": json.dumps(p, ensure_ascii=False),
                           "ai": json.dumps({"read": ar, "parsed": an},
                                            ensure_ascii=False)})
    os.makedirs(OUT, exist_ok=True)
    with open(QUEUE, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["id", "category", "manual_label",
                                               "manual_note", "ai_safety_flags",
                                               "room", "at", "author", "text",
                                               "context", "parser", "ai"])
        writer.writeheader()
        writer.writerows(review)
    latencies.sort()
    summary = {"corpus": len(base), "ai_processed": len(ai),
               "ai_successful": sum(not (a.get("ai_raw") or {}).get("_error") for a in ai.values()),
               "reused_identical_contexts": sum(bool(a.get('reused_from')) for a in ai.values()),
               "counts": dict(counts), "review_rows": len(review),
               "ai_safety_flags": dict(safety_counts),
               "manually_labeled": sum(bool(r["manual_label"]) for r in review),
               "input_tokens": input_tokens, "output_tokens": output_tokens,
               "model_latency_ms_p50": latencies[len(latencies)//2] if latencies else None,
               "model_latency_ms_p95": latencies[int(len(latencies)*.95)] if latencies else None,
               "note": "Disagreements are candidates, not labeled errors or trades."}
    with open(SUMMARY, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--prepare", action="store_true")
    ap.add_argument("--ai-all", action="store_true")
    ap.add_argument("--ai-limit", type=int)
    ap.add_argument("--ai-sample", type=int)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--max-requests", type=int, default=100, help="Maximum API requests per run (default 100); no automatic retries")
    ap.add_argument('--include-history', action='store_true')
    ap.add_argument('--since', help='First Eastern date, YYYY-MM-DD')
    ap.add_argument('--until', help='Last Eastern date, YYYY-MM-DD')
    ap.add_argument('--output-dir', help='Separate measurement folder for an expanded corpus')
    ap.add_argument('--reuse-from', help='Earlier measurement folder; reuse exact model/context matches only')
    args = ap.parse_args()
    for date in (args.since, args.until):
        if date:
            datetime.strptime(date, '%Y-%m-%d')
    if args.output_dir:
        OUT = os.path.abspath(args.output_dir)
        PREPARED = os.path.join(OUT, 'corpus.jsonl')
        AI_OUT = os.path.join(OUT, 'ai-context.jsonl')
        QUEUE = os.path.join(OUT, 'disagreements.csv')
        SUMMARY = os.path.join(OUT, 'summary.json')
    if args.include_history and not args.output_dir:
        ap.error('--include-history requires --output-dir to preserve the original replay')
    if args.include_history and os.path.exists(AI_OUT) and os.path.getsize(AI_OUT):
        ap.error('Use a new output directory for a refreshed historical corpus')
    if args.prepare or not (args.ai_all or args.ai_limit is not None
                           or args.ai_sample is not None or args.report):
        prepare(args.include_history, args.since, args.until)
    elif args.include_history:
        prepare(True, args.since, args.until)
    if args.ai_all or args.ai_limit is not None or args.ai_sample is not None:
        ai_all(args.ai_sample if args.ai_sample is not None else args.ai_limit,
               max(1, min(4, args.workers)), args.ai_sample is not None, args.reuse_from, max(1, args.max_requests))
    if args.report:
        report()
