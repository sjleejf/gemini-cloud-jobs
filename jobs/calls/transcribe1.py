# -*- coding: utf-8 -*-
"""transcribe1.py — one call → transcript with who-said-what through Google's speech-to-text model Gemini Transcribe 1
(owner chose it 2026-12-18 after a test on 4 calls the phone itself had labelled: names right, nothing dropped,
who-said-what 98.5 % vs 100 % for the Flash method; README of @개인 자료 검색 "Gemini Transcribe 1 test").

How:
- The model takes audio + a word list, no instructions. Its speaker separation works on ≤ 15 min, so a call is sent in
  10-minute pieces (a call ≤ 14 min goes whole) — any length works, a 3-hour call = 18 requests.
- Each piece is sent as [the owner's voice sample][1 s silence][piece]: the speaker label heard in the sample = 나.
  If the sample's words are not clearly one label (< 60 %), that piece's speakers are written `?` (never guessed).
- The word list (names + church words, ≤ 1,000) biases the spelling of names.
- No title line (the model writes none).

Result has the same shape as transcribe.stitch(): {'title': None, 'lines': [(time, 'me'|'other'|'other2'|'?', text)],
'silent': bool}, so run.py / calls_local.py write it with transcribe.to_samsung_layout().

Quota: a separate per-model allowance; same key rules as gemini.py (429 → next key, per-day 429 parks the key, 403 "free
tier not available" skips the key, 503 → the model is busy: stop). Usage lines go through gemini._log (PC: usage.jsonl).
"""
import base64
import json
import os
import time
import urllib.error
import urllib.request

import transcribe as T          # ffmpeg helpers, MP3 settings; also puts the repo root on sys.path
gemini = T.gemini

MODEL = 'gemini-transcribe-1'
URL = 'https://generativelanguage.googleapis.com/v1beta/interactions'
PIECE = 600                     # 10-minute pieces …
SINGLE = 840                    # … unless the call is ≤ 14 min (sample + call stays under the 15-min limit)
LANGS = ['ko-KR', 'en-US']
OWNER_SHARE = 0.6               # the sample's words must be ≥ 60 % one speaker label to call that label 나
LINE_MAX = 300                  # one transcript line at most this many characters (as the Flash method)
TIMEOUT = 600


class Unavailable(Exception):
    """The model cannot be asked now (every key spent / refused, or busy) — not the call's fault."""


class Failed(Exception):
    """This call got no usable answer."""


OWNER = ['이상준', '이상준 목사']   # the owner's own name is not in the word list (it was heard as 이창주, 2026-12-18)


def terms(vocab):
    v = vocab or {}
    return list(dict.fromkeys(t for t in OWNER + (v.get('names') or []) + (v.get('words') or []) if t and len(t) <= 100))[:1000]


def make_piece(ref, mp3, start, length, out):
    """[voice sample][1 s silence][mp3 from start, length s] → one mono 16 kHz mp3."""
    T.run(['ffmpeg', '-y', '-loglevel', 'error', '-i', ref, '-f', 'lavfi', '-t', '1', '-i', 'anullsrc=r=16000:cl=mono',
           '-ss', str(start), '-t', str(length), '-i', mp3,
           '-filter_complex', '[0:a]aresample=16000,aformat=channel_layouts=mono[a];[1:a]aformat=channel_layouts=mono[b];'
           '[2:a]aresample=16000,aformat=channel_layouts=mono[c];[a][b][c]concat=n=3:v=0:a=1[o]',
           '-map', '[o]', *T.MP3, out])
    return out


def ask(path, words, task, units=1):
    """One piece → the model's JSON answer. Raises Unavailable / Failed."""
    with open(path, 'rb') as f:
        audio = base64.b64encode(f.read()).decode()
    body = json.dumps({'model': MODEL,
                       'input': [{'type': 'audio', 'data': audio, 'mime_type': 'audio/mpeg'}],
                       'generation_config': {'transcription_config': {
                           'language_codes': LANGS, 'custom_vocabulary': words,
                           'mode': {'type': 'verbatim', 'diarization_mode': 'speaker',
                                    'timestamp_granularities': ['word']}}}}).encode('utf-8')
    pool = gemini.keys()
    if not pool:
        raise Unavailable('no GEMINI_API_KEY_n')
    order = [pool[(gemini._START + j) % len(pool)] for j in range(len(pool))]
    skipped = gemini._skipped()
    last = None
    for label, key in order:
        if (MODEL, label) in gemini._PARKED or label in skipped:
            continue
        for attempt in (1, 2):
            t0 = time.time()
            try:
                req = urllib.request.Request(URL, data=body, method='POST',
                                             headers={'Content-Type': 'application/json', 'x-goog-api-key': key})
                with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                    res = json.loads(r.read())
            except urllib.error.HTTPError as e:
                detail = e.read().decode('utf-8', 'ignore')
                gemini._log(label, MODEL, 'quota' if e.code == 429 else 'error', task, units,
                            http=e.code, pc=len(body), dur=int((time.time() - t0) * 1000))
                last = f'HTTP {e.code} {label}: {detail[:200]}'
                if e.code == 429:
                    if 'PerDay' in detail or 'per day' in detail.lower():
                        gemini._PARKED.add((MODEL, label))
                    break                                   # next key
                if e.code == 403 and 'free tier' in detail.lower():
                    gemini._skip_key(label); skipped[label] = 1
                    break
                if e.code == 503:
                    raise Unavailable(last)                 # the model is busy for every key
                if e.code >= 500 and attempt == 1:
                    time.sleep(3)
                    continue
                if e.code >= 500:
                    break
                raise Failed(last)                          # 400 etc.: this audio, not the key
            except Exception as e:                          # timeout / network: next key
                gemini._log(label, MODEL, 'error', task, units, pc=len(body), dur=int((time.time() - t0) * 1000))
                last = f'{type(e).__name__} {label}: {e}'
                break
            gemini._log(label, MODEL, 'ok', task, units, pt=(res.get('usage') or {}).get('total_input_tokens'),
                        ct=(res.get('usage') or {}).get('total_output_tokens'), pc=len(body),
                        dur=int((time.time() - t0) * 1000))
            return res
    raise Unavailable(last or 'every key parked for today')


def _sec(s):
    try:
        return float(str(s).rstrip('s') or 0)
    except ValueError:
        return 0.0


def words_of(res):
    """[(speaker label, start seconds, word)] from the answer's word annotations."""
    out = []
    for step in res.get('steps') or []:
        for c in step.get('content') or []:
            raw = (c.get('text') or '').encode('utf-8')
            for a in c.get('annotations') or []:
                if a.get('type') != 'word_info':
                    continue
                w = a.get('text')
                if w is None and 'start_index' in a:
                    w = raw[a['start_index']:a['end_index']].decode('utf-8', 'replace')
                if w and w.strip():
                    out.append((str(a.get('speaker')), _sec(a.get('start_offset', 0)), w.strip()))
    return out


def stamp(s):
    s = int(s)
    return f'{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}' if s >= 3600 else f'{s // 60:02d}:{s % 60:02d}'


def label_piece(words, ref_len):
    """→ ({speaker label: 'me'|'other'|'other2'|'?'}, owner share) for one piece."""
    in_ref, after = {}, {}
    for spk, t, _w in words:
        d = in_ref if t < ref_len - 0.5 else after
        d[spk] = d.get(spk, 0) + 1
    owner, share = None, 0.0
    if in_ref:
        owner = max(in_ref, key=in_ref.get)
        share = in_ref[owner] / sum(in_ref.values())
    if share < OWNER_SHARE:
        return {s: '?' for s in after}, share
    names, k = {owner: 'me'}, 0
    for s in sorted((s for s in after if s != owner), key=lambda s: -after[s]):
        k += 1
        names[s] = 'other' if k == 1 else f'other{k}'
    return names, share


def transcribe_call(mp3, dur, ref, vocab=None, task='sjindex_calls', say=print):
    """One call (mp3, its length) → stitch-shaped result. Raises Unavailable / Failed."""
    words = terms(vocab)
    ref_len = T.duration(ref) + 1.0
    spans = [(0.0, dur)] if dur <= SINGLE else [(s, min(PIECE, dur - s)) for s in range(0, int(dur - 5), PIECE)]
    lines, cur, chars = [], None, 0
    for k, (start, length) in enumerate(spans):
        piece = f'{mp3}.t1_{k}.mp3'
        try:
            make_piece(ref, mp3, start, length, piece)
            res = ask(piece, words, task)
        finally:
            if os.path.exists(piece):
                os.remove(piece)
        ws = words_of(res)
        names, _share = label_piece(ws, ref_len)
        cur = None                                           # a new piece starts a new line
        for spk, t, w in ws:
            if t < ref_len - 0.5:
                continue                                     # the sample itself
            who = names.get(spk, '?')
            at = start + max(0.0, t - ref_len)
            if cur and cur[1] == who and len(cur[2]) + len(w) < LINE_MAX:
                cur[2] += ' ' + w
            else:
                cur = [stamp(at), who, w]
                lines.append(cur)
            chars += len(w)
    return {'title': None, 'lines': [tuple(l) for l in lines], 'silent': chars == 0}
