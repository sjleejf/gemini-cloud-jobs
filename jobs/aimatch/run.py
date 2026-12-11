# -*- coding: utf-8 -*-
"""aimatch — Gemini matches the LEB English to the Hebrew word groups of the verses the 떠디 app's rule-based matcher is
unsure about (@SJ's H∕G 떠디, owner's order 2026-12-11), and puts the result into the app itself.

Why: the app shows the part of the LEB that belongs to the Hebrew on screen in white, the rest grey. Until now a
rule-based guesser (align.py, dictionary meanings) decided which English belongs to which Hebrew group. The PC picked
the ~5,400 Old Testament verses where that guess has weak evidence (aimatch_pick.py) and queued them here.

Flow per batch (one Gemini request, ~1,000-1,500 Hebrew words of whole verses):
  1. prompt = RULES + per verse: the LEB English and the Hebrew groups (pointed words + a short dictionary meaning).
  2. the answer cuts the English into consecutive chunks, each labelled with a group number.
  3. check, verse by verse (`check_verse`): the chunks, joined, must give back the LEB exactly (spaces ignored); every
     label must be a real group. A bad verse goes to the retry pool (asked again later in a small batch, at most
     MAX_TRIES times); the good ones are kept.
  4. the good verses are written to results/<Book>.json (the overlay the PC's export also reads) and the book is
     re-published into the app's public bucket `corpus-test` (new hashed book file + manifest), so it is live without
     the PC. A verse is applied only if its LEB in the app is still the same text (sha) and its group head ids exist.
Models: config 'models' in order (3.8-flash first; 3.6-flash only if the owner's test allowed it). NEVER Claude.

Bucket layout (private bucket `cloud-jobs`, all under  aimatch/ ):
  queue/index.json            {"batches": [{"id": "Gen/b001", "verses": N, "words": W}, ...]}      (PC writes once)
  queue/<id>.json             {"verses": [{book, key, leb, sha, heads, groups}]}                     (PC writes once)
  config.json                 budgets / models / enabled switch (see DEFAULTS)                       (PC may edit)
  answers/<id>.json           {model, at, ok: [...], bad: {...}}                                    (this job)
  answers/index.json          {"done": {id: {model, ts}}}                                           (this job)
  retry.json                  {"pool": {"Gen 1:1": verse}, "tries": {"Gen 1:1": n}}                 (this job)
  results/<Book>.json         {"ch:v": {"sha", "heads", "tiles": [[tokenId, start, end], ...], "model"}}   (this job)
  status.json                 progress for the owner's page (counts only)                           (this job)

PUBLIC repo = public logs: this job prints batch ids, counts and model names only — never a prompt, an answer or Bible text.
Environment: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, GEMINI_API_KEY_1..6 (optional AIMATCH_MAX_REQUESTS=N for a test run).
"""
import datetime
import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
import cloudstate  # noqa: E402
import gemini  # noqa: E402

JOB = 'aimatch'
gemini.JOB, gemini.SOURCE = JOB, '떠디(클라우드)'
DATA = cloudstate.data_dir(JOB)
STATE = os.path.join(DATA, 'state.json')
P = JOB + '/'
APP_BUCKET = 'corpus-test'
MAX_TRIES = 3            # a verse whose answer fails the check this often keeps the rule-based match
RETRY_BATCH = 30         # verses per retry request

try:
    from zoneinfo import ZoneInfo
    LA = ZoneInfo('America/Los_Angeles')
    KST = ZoneInfo('Asia/Seoul')
except Exception:
    LA = datetime.timezone(datetime.timedelta(hours=-8))
    KST = datetime.timezone(datetime.timedelta(hours=9))

DEFAULTS = {
    'enabled': True,
    'run_minutes': 300,
    'gap_min': 9,
    'rest_min_503': 25,
    'rest_min_other': 12,
    'max_fails': 3,                      # a whole batch that fails this many times is set aside
    'models': {'gemini-3.8-flash': {'daily': 30}},
    'temperature': 0.2,
    'max_output_tokens': 32768,
    'timeout': 300,
}

RULES = """You are aligning Hebrew Bible verses with their English translation, the Lexham English Bible (LEB).
For each verse below you get the LEB English and the Hebrew split into numbered GROUPS (a group = a few Hebrew words;
after each word, in parentheses, a short dictionary meaning — only a hint, the LEB often words it differently).

TASK: cut the LEB English of each verse into consecutive chunks and label every chunk with the number of the Hebrew group
it translates.

RULES
1. Copy the English EXACTLY, character for character (punctuation, quotation marks, dashes, capitals). Joined together,
   a verse's chunks must give back its whole LEB text, in order — nothing left out, added, reordered or corrected.
2. As few chunks as possible: start a new chunk only where the next English word belongs to a different group.
3. English word order often differs from the Hebrew. When a group's English is interrupted by another group's words
   ("for [your servant] had said"), that group gets two chunks.
4. The small English words a Hebrew word needs (articles, "of", prepositions from prefixes, helping verbs like
   "will/have/were", subject pronouns from a verb's ending, "my/his/them" from a pronoun suffix) go with that word's group.
5. A leading "And / Then / But / Now / So" that renders the vav (וְ / וַ) on a group's FIRST word goes with that group.
6. English added only for sense (no Hebrew behind it) goes with the group whose phrase it belongs to.
7. Punctuation stays with the word it touches: a comma, period or closing quotation mark with the word before it, an
   opening quotation mark with the word after it.
8. A group the LEB leaves untranslated simply gets no chunk. Never use a number that is not one of the verse's groups.

ANSWER: JSON only, every verse below as a key:
{"Gen 23:20": [[2, "And the field and the cave which was in it"], [1, "passed"], [2, "to Abraham"], ...], ...}
"""

ACCENTS = re.compile('[֑-ֽ֯׀׃ׅׄ]')
SPACE = re.compile(r'\s+')
TAG = re.compile(r'<[^>]+>')
SAME = str.maketrans({'“': '"', '”': '"', '‘': "'", '’': "'", '—': '-', '–': '-', ' ': ' '})


def say(msg):
    print(msg, flush=True)


def norm_leb(html):
    """= align.norm_leb on the PC = the app's contextLeb for one verse."""
    return SPACE.sub(' ', TAG.sub('', html)).strip()


def leb_sha(leb):
    return hashlib.sha1(leb.encode('utf-8')).hexdigest()[:12]


# ── prompt and the check ───────────────────────────────────────────────────────────────
def build_prompt(verses):
    out = [RULES]
    for v in verses:
        out.append(f"=== {v['book']} {v['key']}")
        out.append('LEB: ' + v['leb'])
        for i, g in enumerate(v['groups'], 1):
            out.append(f'{i}: ' + ' '.join(f'{ACCENTS.sub("", h)} ({gl})' if gl else ACCENTS.sub('', h) for h, gl in g))
    return '\n'.join(out) + '\n'


def parse_answer(text):
    t = (text or '').strip()
    if t.startswith('```'):
        t = t.split('```', 2)[1]
        t = t[4:] if t.startswith('json') else t
    try:
        return json.loads(t[t.find('{'):t.rfind('}') + 1])
    except Exception:
        return None


def check_verse(v, chunks):
    """-> (tiles, None) or (None, problem). tiles = [[head token id, start, end], ...] over the normalized LEB,
    start/end = first/last non-space character of each run of chunks with one label (the align_<Book>.json format)."""
    leb, n = v['leb'], len(v['groups'])
    if not isinstance(chunks, list) or not chunks:
        return None, 'no chunks'
    idx = [i for i, c in enumerate(leb) if not c.isspace()]
    flat = ''.join(leb[i] for i in idx).translate(SAME)
    pos, runs = 0, []
    for c in chunks:
        if not (isinstance(c, list) and len(c) == 2 and isinstance(c[1], str)):
            return None, 'bad chunk'
        try:
            g = int(c[0])
        except Exception:
            return None, 'bad label'
        if not 1 <= g <= n:
            return None, 'label out of range'
        piece = SPACE.sub('', c[1]).translate(SAME)
        if not piece:
            continue
        if flat[pos:pos + len(piece)] != piece:
            return None, 'English not copied exactly'
        s, e = idx[pos], idx[pos + len(piece) - 1] + 1
        pos += len(piece)
        if runs and runs[-1][0] == g:
            runs[-1][2] = e
        else:
            runs.append([g, s, e])
    if pos != len(flat):
        return None, 'English incomplete'
    return [[v['heads'][g - 1], s, e] for g, s, e in runs], None


# ── bucket helpers ─────────────────────────────────────────────────────────────────────
def jget(path, default=None):
    blob = cloudstate.get(P + path)
    if blob is None:
        return default
    try:
        return json.loads(blob.decode('utf-8'))
    except Exception:
        return default


def jput(path, obj):
    cloudstate.put(P + path, json.dumps(obj, ensure_ascii=False).encode('utf-8'), 'application/json')


def app_req(method, name, data=None, cache=None):
    url, key = cloudstate._creds()
    h = {'apikey': key, 'Authorization': 'Bearer ' + key}
    if data is not None:
        h.update({'Content-Type': 'application/json', 'x-upsert': 'true'})
        if cache:
            h['cache-control'] = cache
    if method == 'DELETE':
        r = urllib.request.Request(f'{url}/storage/v1/object/{APP_BUCKET}', method='DELETE',
                                   data=json.dumps({'prefixes': [name]}).encode(), headers={**h, 'Content-Type': 'application/json'})
    else:
        r = urllib.request.Request(f'{url}/storage/v1/object/{APP_BUCKET}/{name}', method=method, data=data, headers=h)
    with urllib.request.urlopen(r, timeout=180) as resp:
        return resp.read()


def publish(book, st):
    """Fold results/<book>.json into the app's live book file. -> number of verses applied."""
    res = jget(f'results/{book}.json') or {}
    if not res:
        return 0
    man = json.loads(app_req('GET', 'manifest.json'))
    ent = man.get('books', {}).get(book)
    if not ent:
        say(f'aimatch: {book} is not in the app manifest — not published')
        return 0
    data = json.loads(app_req('GET', ent['file']))
    ids = {t[0] for u in data['units'] for t in u[5]}
    n = 0
    for key, r in res.items():
        vv = data['verses'].get(key)
        if not vv or leb_sha(norm_leb(vv[0])) != r['sha'] or not all(h in ids for h in r['heads']):
            continue
        new = list(vv[:2]) + [r['tiles']]
        if vv != new:
            data['verses'][key] = new
        n += 1
    blob = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    fname = f'{book}.{hashlib.sha1(blob).hexdigest()[:8]}.json'
    if fname == ent['file']:
        return n
    app_req('POST', fname, blob, 'public, max-age=31536000, immutable')
    man = json.loads(app_req('GET', 'manifest.json'))          # re-read just before writing: keep everyone else's entries
    if book not in man.get('books', {}):
        return 0
    old = man['books'][book]['file']
    man['books'][book]['file'] = fname
    man['updated_at'] = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    app_req('POST', 'manifest.json', json.dumps(man).encode('utf-8'), 'no-cache')
    # delete the file this job replaced LAST time (not the one just replaced: a client may still hold the old manifest)
    mine = st.setdefault('published', {}).setdefault(book, [])
    if mine and mine[-1] != old:
        mine.clear()
    mine.append(old)
    while len(mine) > 1:
        gone = mine.pop(0)
        try:
            app_req('DELETE', gone)
        except Exception:
            pass
    return n


# ── budget / time ──────────────────────────────────────────────────────────────────────
def load_cfg():
    cfg = json.loads(json.dumps(DEFAULTS))
    for k, v in (jget('config.json') or {}).items():
        if k in cfg:
            cfg[k] = v
    return cfg


def load_state():
    try:
        with open(STATE, encoding='utf-8') as f:
            st = json.load(f)
    except Exception:
        st = {}
    for k, v in (('day', ''), ('spent', {}), ('ok', {}), ('last_ts', {}), ('rest_until', {}), ('parked_until', {}),
                 ('fails', {}), ('stuck', {}), ('days', {}), ('recent', []), ('published', {}), ('given_up', 0), ('done_by_book', {})):
        st.setdefault(k, v)
    return st


def save_state(st):
    os.makedirs(DATA, exist_ok=True)
    with open(STATE, 'w', encoding='utf-8') as f:
        json.dump(st, f)


def la_day(now):
    return datetime.datetime.fromtimestamp(now, LA).date().isoformat()


def la_midnight_after(now):
    n = datetime.datetime.fromtimestamp(now, LA)
    return (n + datetime.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def day_share(now):
    n = datetime.datetime.fromtimestamp(now, LA)
    return (n.hour * 3600 + n.minute * 60 + n.second) / 86400.0


def eligible(model, mcfg, cfg, st, now):
    if now < st['parked_until'].get(model, 0):
        return 'every key out of daily quota'
    if now < st['rest_until'].get(model, 0):
        return 'resting'
    hrs = mcfg.get('kst_hours')
    if hrs and datetime.datetime.fromtimestamp(now, KST).hour not in hrs:
        return 'outside its good hours'
    spent, daily = st['spent'].get(model, 0), int(mcfg.get('daily', 0))
    if spent >= daily:
        return 'day budget used'
    if spent >= math.floor(daily * day_share(now)) + 2:
        return 'ahead of the clock'
    if now - st['last_ts'].get(model, 0) < cfg['gap_min'] * 60:
        return 'spacing'
    return None


def usage_lines():
    try:
        with open(os.path.join(DATA, '_usage.jsonl'), encoding='utf-8') as f:
            return [json.loads(ln) for ln in f if ln.strip()]
    except OSError:
        return []


def kst_date(now):
    return datetime.datetime.fromtimestamp(now, KST).date().isoformat()


def day_rec(st, now):
    return st['days'].setdefault(kst_date(now), {'verses': 0, 'requests': 0, 'answered': 0, 'models': {}})


# ── work ───────────────────────────────────────────────────────────────────────────────
def next_work(index, answers, retry, st, cfg):
    """-> (batch id, [verses]) or None. Main queue first, then the retry pool in small batches."""
    done = answers.get('done', {})
    for b in index.get('batches', []):
        if b['id'] in done or st['fails'].get(b['id'], 0) >= cfg['max_fails']:
            continue
        item = jget(f'queue/{b["id"]}.json')
        if not item:
            st['fails'][b['id']] = cfg['max_fails']
            st['stuck'][b['id']] = 'item missing'
            continue
        return b['id'], item['verses']
    pool = [v for k, v in retry.get('pool', {}).items() if retry['tries'].get(k, 0) < MAX_TRIES]
    if pool:
        return 'retry', pool[:RETRY_BATCH]
    return None


def attempt(model, mcfg, cfg, st, bid, verses, answers, retry):
    """One request. -> 'answered' | 'next' (try the next model) | 'stop'."""
    now = time.time()
    tag = model.replace('gemini-', '').replace('-flash', '')
    n0 = len(usage_lines())
    st['last_ts'][model] = now
    err = text = None
    words = sum(len(g) for v in verses for g in v['groups'])
    try:
        _, text = gemini.generate(build_prompt(verses), [model], json_mode=True, temperature=cfg['temperature'],
                                  max_tokens=cfg['max_output_tokens'], timeout=mcfg.get('timeout') or cfg['timeout'],
                                  task='aimatch', units=len(verses))
    except gemini.GeminiError as e:
        err = str(e)
    secs = round(time.time() - now, 1)
    lines = usage_lines()[n0:]
    d = day_rec(st, now)
    for r in lines:
        st['spent'][r['model']] = st['spent'].get(r['model'], 0) + 1
    d['requests'] += max(1, len(lines))
    rec = {'at': int(now), 'batch': bid, 'model': model, 'verses': len(verses), 'words': words, 'secs': secs}
    if err is not None:
        if 'every key parked' in err or ('HTTP 429' in err and 'PerDay' in err):
            st['parked_until'][model] = la_midnight_after(now) + 120
            rec['outcome'] = 'quota'
        elif 'HTTP 503' in err:
            st['rest_until'][model] = time.time() + cfg['rest_min_503'] * 60
            rec['outcome'] = 'busy'
        elif 'MAX_TOKENS' in err:
            st['fails'][bid] = st['fails'].get(bid, 0) + 1
            rec['outcome'] = 'cut_off'
        else:
            st['rest_until'][model] = time.time() + cfg['rest_min_other'] * 60
            rec['outcome'] = 'timeout' if 'timed out' in err.lower() else 'error'
        say(f'aimatch: {bid} {tag}: {rec["outcome"]}')
        st['recent'] = (st['recent'] + [rec])[-200:]
        return 'next'
    ans = parse_answer(text)
    if not isinstance(ans, dict):
        st['fails'][bid] = st['fails'].get(bid, 0) + 1
        if bid != 'retry' and st['fails'][bid] >= cfg['max_fails']:
            st['stuck'][bid] = 'answer is not JSON'
        rec['outcome'] = 'rejected'
        say(f'aimatch: {bid} {tag}: answer is not JSON (fail {st["fails"][bid]})')
        st['recent'] = (st['recent'] + [rec])[-200:]
        return 'stop'
    ok, bad, by_book = [], {}, {}
    for v in verses:
        vk = f"{v['book']} {v['key']}"
        tiles, problem = check_verse(v, ans.get(vk))
        if problem:
            bad[vk] = problem
            retry['pool'][vk] = v
            retry['tries'][vk] = retry['tries'].get(vk, 0) + 1
            continue
        ok.append(vk)
        retry['pool'].pop(vk, None)
        by_book.setdefault(v['book'], {})[v['key']] = {'sha': v['sha'], 'heads': v['heads'], 'tiles': tiles, 'model': model}
    st['given_up'] = sum(1 for k in retry['pool'] if retry['tries'].get(k, 0) >= MAX_TRIES)
    for book, new in by_book.items():
        res = jget(f'results/{book}.json') or {}
        res.update(new)
        jput(f'results/{book}.json', res)
        st['done_by_book'][book] = len(res)
    jput('retry.json', retry)
    if bid != 'retry':
        jput(f'answers/{bid}.json', {'model': model, 'at': int(time.time()), 'ok': ok, 'bad': bad})
        answers['done'][bid] = {'model': model, 'ts': int(time.time())}
        jput('answers/index.json', answers)
        st['fails'].pop(bid, None)
    st['ok'][model] = st['ok'].get(model, 0) + 1
    d['answered'] += 1
    d['verses'] += len(ok)
    d['models'][model] = d['models'].get(model, 0) + 1
    rec.update(outcome='answered', ok=len(ok), bad=len(bad))
    st['recent'] = (st['recent'] + [rec])[-200:]
    say(f'aimatch: {bid} {tag}: ok {len(ok)}, bad {len(bad)} of {len(verses)} verses')
    for book in by_book:
        try:
            n = publish(book, st)
            say(f'aimatch: {book} published ({n} AI-matched verses live)')
        except Exception as e:                          # the results are safe in the bucket; the next batch publishes again
            say(f'aimatch: {book} publish failed: {type(e).__name__}')
    return 'answered'


def write_status(st, index, answers, retry, cfg, now, note=''):
    per_book = {}
    for b in index.get('batches', []):
        bk = b['id'].split('/')[0]
        e = per_book.setdefault(bk, {'total': 0, 'done': 0})
        e['total'] += b['verses']
    for bk, e in per_book.items():
        e['done'] = st['done_by_book'].get(bk, 0)
    total = sum(e['total'] for e in per_book.values())
    done = sum(e['done'] for e in per_book.values())
    days = sorted(st['days'].items())[-30:]
    rate = 0
    if len(days) >= 2:
        recent = [d['verses'] for _, d in days[-4:-1]] or [days[-1][1]['verses']]
        rate = sum(recent) / len(recent)
    left = total - done - st['given_up']
    jput('status.json', {
        'updated': datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'enabled': cfg.get('enabled', True), 'note': note,
        'verses_total': total, 'verses_done': done, 'given_up': st['given_up'],
        'retry_waiting': sum(1 for k in retry.get('pool', {}) if retry['tries'].get(k, 0) < MAX_TRIES),
        'batches_total': len(index.get('batches', [])), 'batches_answered': len(answers.get('done', {})),
        'stuck': st['stuck'], 'books': per_book,
        'models': {m: c.get('daily') for m, c in cfg['models'].items()},
        'spent_today': st['spent'], 'rate_per_day': round(rate), 'eta_days': (math.ceil(left / rate) if rate and left > 0 else (0 if left <= 0 else None)),
        'days': [dict(date=k, **v) for k, v in reversed(days)],
    })


def main():
    t0 = time.time()
    cloudstate.pull(JOB)
    cfg, st = load_cfg(), load_state()
    index = jget('queue/index.json') or {'batches': []}
    answers = jget('answers/index.json') or {'done': {}}
    retry = jget('retry.json') or {'pool': {}, 'tries': {}}
    retry.setdefault('pool', {})
    retry.setdefault('tries', {})
    say(f'aimatch: {len(index["batches"])} batches, {len(answers["done"])} answered, models {", ".join(cfg["models"])}')
    more, last_cfg, sent = False, t0, 0
    max_req = int(os.environ.get('AIMATCH_MAX_REQUESTS', '0') or 0)
    while True:
        now = time.time()
        if max_req and sent >= max_req:
            say(f'aimatch: test limit of {max_req} request(s) reached')
            break
        if now - t0 > cfg['run_minutes'] * 60:
            more = True
            say('aimatch: run time used up — handing over to the next run')
            break
        if now - last_cfg > 600:
            cfg, last_cfg = load_cfg(), now
        if not cfg.get('enabled', True):
            say('aimatch: switched off in config.json — stopping')
            break
        today = la_day(now)
        if st['day'] != today:
            st.update(day=today, spent={}, ok={}, rest_until={}, parked_until={})
        work = next_work(index, answers, retry, st, cfg)
        if not work:
            say('aimatch: nothing left (every verse matched or given up)')
            write_status(st, index, answers, retry, cfg, now, 'finished')
            break
        bid, verses = work
        open_models = [m for m, c in cfg['models'].items() if eligible(m, c, cfg, st, now) is None]
        if not open_models:
            time.sleep(60)
            continue
        for model in open_models:
            outcome = attempt(model, cfg['models'][model], cfg, st, bid, verses, answers, retry)
            sent += 1
            save_state(st)
            write_status(st, index, answers, retry, cfg, time.time())
            cloudstate.push(JOB)
            if outcome != 'next':
                break
    save_state(st)
    write_status(st, index, answers, retry, cfg, time.time())
    cloudstate.push(JOB)
    out = os.environ.get('GITHUB_OUTPUT')
    if out:
        with open(out, 'a', encoding='utf-8') as f:
            f.write(f'more={"true" if more else "false"}\n')


if __name__ == '__main__':
    main()
