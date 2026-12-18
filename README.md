# gemini-cloud-jobs

Background Gemini jobs that run on GitHub Actions. The repository is **public** so that the Actions
minutes are free (a private repository gets only 2,000 a month, which the old jobs used up).

**Nothing private is ever committed here.** Each job keeps its data — inputs, results, progress — in
`jobs/<job>/data/`, which is gitignored and travels to and from a *private* Supabase Storage bucket
around every run (`cloudstate.py`). API keys and the database key are repository secrets.
`check_public.py` fails the build if a credential, a data folder or a large file is ever tracked.

## Pieces

| file | what |
|---|---|
| `gemini.py` | Gemini calls over the 6-key pool (`GEMINI_API_KEY_1..6`): rotating start key, 429 → next key, 503 → give the model up at once (a busy answer still spends the day's allowance). Logs every response. |
| `cloudstate.py` | `pull` / `push` a job's data folder from / to the private bucket; `push` also hands the run's usage lines to the shared cloud usage log. `seed` uploads a local folder as a job's data. |
| `check_public.py` | the publish guard. |
| `jobs/selftest/` | proves keys, storage and the guard work; spends no quota unless started with “call”. |
| `.github/workflows/selftest.yml` | runs the self-test on every push. |
| `.github/workflows/job.yml` | the generic runner, **manual only** — no job runs on a schedule. |

## Job `calls` (built + pushed 2026-11-13; scheduled; transcribing since 2026-11-14)
**2026-12-18: Gemini Transcribe 1 first** (`jobs/calls/transcribe1.py`; owner chose it after a 4-call test). One call at a time,
10-minute pieces each with the owner's voice sample in front (the speaker label heard in the sample = 나; < 60 % one label → `?`),
the word list as `custom_vocabulary`, no length limit. `run.py`: T1 for up to `CALLS_T1_MINUTES` (30) per run, then the old Flash
batches for what is left (only when T1 was unavailable or failed a call; T1-failed calls retry T1 after 7 days). T1 per-day 429 →
T1 rests until the LA quota day turns; 503 → 30 min. Calls once refused as "too long" were reopened (`t1_reopened` in state).
Requests log as model `gemini-transcribe-1`, task `sjindex_calls`.
**Status 2026-11-16:** works end to end (~120 transcripts). The 403 `"free tier is not available for this project"` comes
only from keys 1 and 6 when asked from the runner (they work from the PC); keys 2–5 work. **Fixed 2026-11-16:** `gemini.py`
now skips a key that gives that 403 and remembers it in `data/_key_skip.json` (re-asked after 7 days), so the run goes on
with the other keys instead of resting. GitHub's cron fires every 4–7 h here, not every 30 min.
Phone-call recordings (Dropbox ← Dropsync Pro on the phone) → Gemini audio → transcripts with who-said-what back in
Dropbox, read by the PC index (`@내 개인 자료 색인\src_calls.py`). `jobs/calls/`: `run.py` (the job), `transcribe.py`
(audio → mp3 → Gemini → Samsung-style transcript text), `dbx.py` (Dropbox API, team-space root header),
`dropbox_auth.py` (one-time PC sign-in, PKCE). Workflow `calls.yml` (every 30 min; the job exits at once when idle).
Secrets needed in addition to the 6 Gemini keys + Supabase: `DROPBOX_APP_KEY`, `DROPBOX_REFRESH_TOKEN`. Job data in the
bucket: `ref.mp3` (the owner's voice sample, `python cloudstate.py seed calls <folder with ref.mp3>`), `state.json`.
Own request budget per Gemini quota day (the PC pacer cannot see this runner): 40 for the back catalogue + 25 for
fresh calls (≤ 3 days old), ≤ 6 per run; calls packed by audio length (≈ 45 min per request). **Public logs: the job
prints counts only — never a file name or call text.** A public repo's schedule is switched off by GitHub after 60 days
without repo activity — re-enable it in the Actions tab (or push anything).

## Job `segcut` (built 2026-11-24; FINISHED and switched off 2026-12-08: queue empty, cron removed, config enabled=false)
`jobs/segcut/run.py` + workflow `segcut.yml`. The PC (`@SJ's H∕G 떠디\scripts\seg_v2\segcut_queue.py`) puts batches (prompt =
rules + atoms) into the private bucket under `segcut/queue/`; this job answers them one by one with Gemini (3.6-flash all day,
3.8-flash only in its good hours), checks each answer with a copy of `seg_v2.validate`, and stores it in `segcut/answers/`.
The PC task `SegCutIngest` receives the answers, applies them and publishes a book when its last batch is in — the cloud never
touches the app or the database. **Budget (per quota day, every request counts):** 3.6 = 28, 3.8 = 30, both in `config.json`
in the bucket and mirrored in the PC's `@Gemini 관련\cloud_budget.json` so the PC pacer keeps them out of its own share.
**Hydrogen trial (2026-11-26):** `gemini-4-hydrogen` gets the first chance at a batch (20 requests/day, 420 s limit); if it
does not answer or fails the check, the same batch goes on to 3.8-flash (good hours) and then 3.6-flash. A bad trial answer
never counts against the batch. `status.json` keeps `tally` + `recent`; PC report: `@Gemini 관련\hydrogen_report.py`.
Off switch: `"trial": {"enabled": false}` in `segcut/config.json`.
Each run loops ~5 h and starts the next one itself (cron every 3 h only restarts a broken chain). Stop: `segcut_queue.py stop`.
Keys 1 and 6 are refused by Google (HTTP 403 “free tier is not available for this project”) from everywhere, so only keys 2–5
work; `gemini.py` skips them by itself. Logs are public: batch ids and counts only.

## Job `aimatch` (built + switched on 2026-12-11)
`jobs/aimatch/run.py` + workflow `aimatch.yml` (cron every 3 h restarts a broken chain; each run loops ~5 h and starts the next).
Gemini **3.8-flash only (never Claude; 3.6 failed the test: it thinks past its output limit)** matches the LEB English to the
Hebrew word groups of the ~5,400 OT verses the 떠디 app's rule-based matcher is unsure about, checks that the chunks rebuild
the LEB exactly, stores results in the private bucket `aimatch/results/<Book>.json` and re-publishes the book into the app's
`corpus-test` bucket itself. Budget: 30 requests per quota day, KST hours 4-7, 9-10, 13-14 (bucket `aimatch/config.json`,
mirrored in `@Gemini 관련\cloud_budget.json`). PC side and details: 떠디 CLAUDE.md "AI word matching of the unsure OT verses".

## Job `live-private` (built + switched on 2026-12-01; no Gemini)
`jobs/live_private.py` + workflow `live-private.yml`. Sunday (21:02-23:45 KST) and Wednesday (22:32-23:45 KST), at a random
time, sets that day's finished live broadcasts to private. Only videos with a live start time on that day; it never sets any
other visibility. Many cron entries (GitHub fires them late) → the first run sleeps to the chosen time, chaining runs when
the wait is over ~5 h. Missed night: caught up until the end of the next day. A push of this job runs a check that changes
nothing. Private bucket: `live-private/youtube.json` (OAuth client + refresh token + random salt), `live-private/state.json`
(days done). If the sign-in is ever renewed on the PC (`token.json` of the upload tool), upload the new refresh token to
`youtube.json`. Off switch: disable the workflow in the Actions tab.

## Adding a job

1. `jobs/<name>/run.py` (+ `requirements.txt` if it needs packages). Read and write only under
   `jobs/<name>/data/`; call Gemini through `gemini.generate(...)` with `gemini.JOB = '<name>'` and
   `gemini.SOURCE = '<the @project it works for, without the @>'`.
2. Put its starting data in the bucket: `python cloudstate.py seed <name> <local folder>`.
3. `python check_public.py`, push, and start it from the Actions tab (“Run a job”). To make it run by
   itself, add a `schedule:` to `job.yml` (or a copy of it for that job).
