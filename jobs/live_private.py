# -*- coding: utf-8 -*-
"""live_private.py — on Sunday and Wednesday nights, make that day's finished live broadcasts private,
at a random time inside a fixed window (KST).

    Sunday     somewhere in 21:02 - 23:45
    Wednesday  somewhere in 22:32 - 23:45

Only videos that really were broadcast live (they have an actualStartTime) on that very day are
touched. Ordinary uploads and trimmed copies have no such time, so they are never changed, and the
script can only ever set "private".

The random time is derived from the date plus a secret salt, so every run of the same day agrees on it
and the public code does not reveal it. A run that starts early sleeps until the time; if that is more
than one run can last, it asks the workflow to start a successor ("more=true"). A run that starts late
(even the next day) does the work at once.

Private bucket (see ../cloudstate.py):  live-private/youtube.json   client_id, client_secret,
                                                                    refresh_token, salt
                                        live-private/state.json     days already done
Public repo, public logs: print dates and counts only — no titles, no video ids, no times.

    python jobs/live_private.py            the real job
    python jobs/live_private.py check      sign in and count the last service day's broadcasts; changes nothing
"""
import datetime as dt
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cloudstate  # noqa: E402

KST = dt.timezone(dt.timedelta(hours=9))
# weekday (Monday = 0) -> (earliest, latest) as (hour, minute) KST
WINDOWS = {6: ((21, 2), (23, 45)), 2: ((22, 32), (23, 45))}
MAX_SLEEP = 5 * 3600 + 15 * 60      # one run sleeps at most this long (GitHub ends a job at 6 h)
LIVE_WAIT = 5 * 60                  # a broadcast still on air: look again this often ...
LIVE_TRIES = 6                      # ... this many times, then fail (the workflow tries again)
API = 'https://www.googleapis.com/youtube/v3/'


def target_for(day, salt):
    """The moment (KST) at which `day`'s broadcasts are to be made private."""
    (h1, m1), (h2, m2) = WINDOWS[day.weekday()]
    first = dt.datetime(day.year, day.month, day.day, h1, m1, tzinfo=KST)
    span = (h2 * 60 + m2 - h1 * 60 - m1) * 60
    digest = hmac.new(salt.encode(), day.isoformat().encode(), hashlib.sha256).digest()
    return first + dt.timedelta(seconds=int.from_bytes(digest[:8], 'big') % (span + 1))


def due_day(now, done):
    """The service day still to be handled: today, or yesterday if it was missed."""
    for back in (1, 0):
        day = now.date() - dt.timedelta(days=back)
        if day.weekday() in WINDOWS and day.isoformat() not in done:
            return day
    return None


def http(url, data=None, headers=None, method=None):
    """JSON request; retries network trouble and server errors. Never prints the URL or the body."""
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read() or b'{}')
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == 3:
                body = e.read().decode('utf-8', 'ignore')
                try:
                    err = json.loads(body).get('error')
                    reason = err if isinstance(err, str) else err['errors'][0]['reason']
                except Exception:
                    reason = 'unknown'
                raise RuntimeError(f'HTTP {e.code} ({reason})') from None
        except OSError:
            if attempt == 3:
                raise RuntimeError('network error') from None
        time.sleep(20 * (attempt + 1))


class YouTube:
    def __init__(self, cred):
        form = urllib.parse.urlencode({
            'client_id': cred['client_id'], 'client_secret': cred['client_secret'],
            'refresh_token': cred['refresh_token'], 'grant_type': 'refresh_token'}).encode()
        tok = http('https://oauth2.googleapis.com/token', form,
                   {'Content-Type': 'application/x-www-form-urlencoded'})
        self.auth = {'Authorization': 'Bearer ' + tok['access_token']}

    def get(self, what, **params):
        return http(API + what + '?' + urllib.parse.urlencode(params), headers=self.auth)

    def broadcasts_of(self, day):
        """The channel's videos that were broadcast live starting on `day` (KST)."""
        uploads = self.get('channels', part='contentDetails', mine='true'
                           )['items'][0]['contentDetails']['relatedPlaylists']['uploads']
        ids = [i['contentDetails']['videoId'] for i in self.get(
            'playlistItems', part='contentDetails', playlistId=uploads, maxResults=50)['items']]
        found = []
        for v in self.get('videos', part='status,liveStreamingDetails', id=','.join(ids))['items']:
            start = v.get('liveStreamingDetails', {}).get('actualStartTime')
            if start and dt.datetime.fromisoformat(start.replace('Z', '+00:00')).astimezone(KST).date() == day:
                found.append(v)
        return found

    def make_private(self, video):
        # an update replaces the whole status block, so send the current one back with one change
        status = dict(video['status'])
        status['privacyStatus'] = 'private'
        status.pop('publishAt', None)
        res = http(API + 'videos?part=status', json.dumps({'id': video['id'], 'status': status}).encode(),
                   dict(self.auth, **{'Content-Type': 'application/json'}), method='PUT')
        if res.get('status', {}).get('privacyStatus') != 'private':
            raise RuntimeError('YouTube accepted the change but the video is not private')


def output(more):
    path = os.environ.get('GITHUB_OUTPUT')
    if path:
        with open(path, 'a', encoding='utf-8') as f:
            f.write(f'more={"true" if more else "false"}\n')


def load(name, default=None):
    blob = cloudstate.get(f'live-private/{name}')
    return default if blob is None else json.loads(blob)


def check():
    yt = YouTube(load('youtube.json'))
    day = dt.datetime.now(KST).date()
    while day.weekday() not in WINDOWS or day == dt.datetime.now(KST).date():
        day -= dt.timedelta(days=1)
    found = yt.broadcasts_of(day)
    private = sum(v['status']['privacyStatus'] == 'private' for v in found)
    # a ::notice:: line shows on the run's page
    print(f'::notice::check: signed in; {day} had {len(found)} live broadcast(s), {private} private. Nothing changed.')


def run():
    cred = load('youtube.json')
    state = load('state.json', {'done': {}})
    now = dt.datetime.now(KST)
    day = due_day(now, state['done'])
    if day is None:
        print('nothing due')
        return output(False)
    wait = (target_for(day, cred['salt']) - now).total_seconds()
    if wait > MAX_SLEEP:
        print(f'{day}: too early for one run, sleeping then handing over', flush=True)
        time.sleep(MAX_SLEEP)
        return output(True)
    if wait > 0:
        print(f'{day}: waiting for the chosen time', flush=True)
        time.sleep(wait)

    for attempt in range(LIVE_TRIES):
        yt = YouTube(cred)                       # sign in after the sleep: an access token lasts 1 h
        found = yt.broadcasts_of(day)
        on_air = [v for v in found if not v['liveStreamingDetails'].get('actualEndTime')]
        todo = [v for v in found if v not in on_air and v['status']['privacyStatus'] != 'private']
        for v in todo:
            yt.make_private(v)
        print(f'{day}: {len(found)} broadcast(s), {len(todo)} made private now, '
              f'{len(on_air)} still on air', flush=True)
        if not on_air:
            break
        if attempt == LIVE_TRIES - 1:
            raise RuntimeError('a broadcast is still on air')
        time.sleep(LIVE_WAIT)

    state['done'][day.isoformat()] = {'broadcasts': len(found),
                                      'finished': dt.datetime.now(KST).isoformat(timespec='seconds')}
    state['done'] = dict(sorted(state['done'].items())[-30:])
    cloudstate.put('live-private/state.json', json.dumps(state, indent=1).encode(), 'application/json')
    # a Sunday handled late must not hide another day that is also due
    output(due_day(dt.datetime.now(KST), state['done']) is not None)


if __name__ == '__main__':
    check() if sys.argv[1:] == ['check'] else run()
