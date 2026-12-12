<div align="center">

<img src="docs/banner.svg" alt="RegDrift: a rule limit of 5 and a bot setting of 100 drifting apart" width="100%">

<br>

[![tests](https://github.com/Ajitesh1234/RegDrift/actions/workflows/run.yml/badge.svg)](https://github.com/Ajitesh1234/RegDrift/actions/workflows/run.yml)
[![live demo](https://img.shields.io/website?url=https%3A%2F%2Fregdrift.onrender.com%2Fhealthz&up_message=live&down_message=asleep&label=demo&style=flat-square&color=2dd4bf)](https://regdrift.onrender.com)
[![last commit](https://img.shields.io/github/last-commit/Ajitesh1234/RegDrift?style=flat-square&color=60a5fa)](https://github.com/Ajitesh1234/RegDrift/commits/main)
[![python](https://img.shields.io/badge/python-3.11-3776ab?style=flat-square&logo=python&logoColor=white)](requirements.txt)
[![license](https://img.shields.io/github/license/Ajitesh1234/RegDrift?style=flat-square&color=94a3b8)](LICENSE)
[![cost](https://img.shields.io/badge/cost-%240-2dd4bf?style=flat-square)](#-limitations-read-before-relying-on-it)
[![views](https://hits.sh/github.com/Ajitesh1234/RegDrift.svg?style=flat-square&label=views&color=60a5fa)](https://hits.sh/github.com/Ajitesh1234/RegDrift/)

**[Live demo](https://regdrift.onrender.com)** ·
**[How it works](#-how-it-works)** ·
**[Results](#-measured-results)** ·
**[Time awareness](#-is-the-circular-still-in-force)** ·
**[Run it](#-run-it)** ·
**[Limitations](#-limitations-read-before-relying-on-it)**

<sub>The live demo runs on a free instance that sleeps when idle, so the first visit can take about a minute.</sub>

</div>

<br>

> **When a regulator publishes a new circular, which of your automated workflows just became non-compliant?**

Banks run hundreds of RPA bots (UiPath, Blue Prism) for KYC, loan processing and reconciliation. Nobody tells the bot
owners when a circular changes a limit or a deadline, so the gap is found in an audit, months later.

**RegDrift reads the circular, extracts the checkable rules, finds the bots they affect, compares each rule with the bot's
real settings, and files a de-duplicated ticket (Jira, GitHub Issues, ServiceNow or e-mail) with the severity and the exact clause, the same day.**

<table>
<tr>
<td width="50%" valign="top">

**What makes it different**

- **Arithmetic before AI.** If a bot exposes the rule's setting, the verdict is a comparison, not an LLM opinion.
- **Knows the difference between *must* and *may*.** A permission the bot ignores is a Low gap, never a violation.
- **Knows what time it is.** Withdrawn, expired and not-yet-effective circulars are caught before any rule is checked.
- **Says what it did not check.** Long circulars and rate limits show up as "not checked", never as a silent pass.
- **Measured, not claimed.** Hand-labelled test sets for both the extraction and the decision layer, run in CI.

</td>
<td width="50%" valign="top">

<img src="findings.png" alt="RegDrift findings page" width="100%">

</td>
</tr>
</table>

<br>

<img src="docs/scorecard.svg" alt="255 tests pass, 44 of 44 verdicts correct, 11 of 11 required rules found, zero cost" width="100%">

<sub>Honest reading: the 11/11 comes from five short circulars that the extraction prompt was tuned on, so it is a best case. The 44/44 is the decision layer, which is plain code and can be tested exactly. Details in [Measured results](#-measured-results).</sub>

---

## 🔎 What it caught on real RBI circulars

| Circular | Finding | Severity |
|---|---|---|
| RBI/2026-27/291 (FX derivatives) | `FX-Derivative-Booking-Bot` still allows rebooking of cancelled contracts (clause a) | 🔴 High |
| | `Hedge-Limit-Checker-Bot` threshold is 100, circular now says 5 (clause c) | 🔴 High |
| | `Hedge-Documentation-Bot` does not capture the "not hedged elsewhere" undertaking (clause d) | 🔴 High |
| | `Hedge-Documentation-Bot` keeps records 5 years, rule needs at least 2 (clause 3) | 🟢 Compliant, no ticket |
| RBI/2026-27/257 (KYC amendment) | `KYC-Document-Verification-Bot` accepts certified copies for NRI/PIO but not the newly permitted FPI | 🟡 Low (`optional_gap`) |

The last row is the distinction that matters: the KYC circular says banks **may** do something. A bot that does not is
not breaking the law, so it gets a *Low optional_gap* ticket, not a *High violation*.
(The bots are simulated and their settings were written to mirror the circulars. See [Limitations](#-limitations-read-before-relying-on-it).)

---

## ⚙️ How it works

<img src="docs/pipeline.svg" alt="Pipeline: ingest, extract, retrieve, reason, act" width="100%">

The five steps are a LangGraph graph, with a plain sequential fallback.

<details>
<summary><b>Design decisions worth knowing</b></summary>

<br>

- **Deterministic before generative.** If a bot exposes the rule's setting (`str_filing_days = 7`), the verdict comes from
  arithmetic, not an LLM. The LLM only judges bots with no matching setting, and may answer *not applicable*. Without a
  matching setting an LLM can never produce a High: it is capped at Medium for a human to confirm, and a "compliant" it
  cannot back up is set aside rather than shown as a green tick.
- **Mandatory vs permissive.** `shall/must` rules produce violations; `may` rules produce Low `optional_gap` tickets.
- **LLM output is untrusted.** Every extracted obligation is schema-validated (operator allow-list, value types);
  malformed items are dropped and counted. The circular text is fenced as data in the prompt.
- **Long circulars are read in sections,** with a visible coverage count, so a 29-page Master Direction is never silently
  truncated. Boilerplate (commencement, titles, legal-powers wording) and rules that merely cite another paragraph are not reported as rules.
- **One time limit for the whole check.** Free-tier rate limits can make every request wait a minute, so the check stops at
  its budget and lists what was not reached instead of running for hours or guessing.
- **Safe to re-run.** Tickets are matched on (bot, clause, circular) against the tracker, so repeat runs create nothing new.
- **Limits read as limits.** A rule worded as a threshold or cap that the model returns as an exact value (`== 5`) is
  read as `<= 5`, so a bot set below the limit is not flagged. Policy rates and reserve ratios stay exact.
- **Auditable.** Each run writes `reports/<circular>.report.json`: input SHA-256, model used, every obligation, every
  finding (including compliant ones) and ticket keys.
- **Resilient.** Rate limits and server errors are retried with backoff; unavailable models are skipped; the pipeline
  degrades to offline keyword rules rather than failing.

</details>

<details>
<summary><b>The same flow as a diagram</b></summary>

```mermaid
flowchart LR
    A[Circular PDF / TXT] --> B[1 Ingest<br/>clean text, dates, withdrawn stamp]
    B --> C[2 Extract obligations<br/>LoRA model -> Groq LLM -> keyword rules]
    C --> D[3 Impact analysis<br/>exact setting match + ChromaDB RAG]
    D --> E[4 Gap reasoning<br/>deterministic check, LLM for the rest]
    E --> F[5 Action<br/>de-duplicated tickets]
    E --> G[(reports/*.json<br/>audit trail)]
    F --> H[Human review<br/>review.py]
    H --> I[labels -> LoRA training data]
    I --> C
```

</details>

---

## 🕰️ Is the circular still in force?

A finding is only worth a ticket if the circular applies today, so RegDrift reads the dates before it reads the rules
(no LLM involved, so it is tested exactly):

| Status | How it is detected | What happens |
|---|---|---|
| 🚫 **Withdrawn** | the diagonal "Withdrawn" stamp RBI prints on withdrawn PDFs (read from the slanted text on the first 3 pages) | nothing is checked, no tickets; `--allow-withdrawn` overrides |
| ⌛ **Expired** | a temporary measure whose "until / till &lt;date&gt;" is in the past | findings are shown, no tickets are filed |
| 🔜 **Upcoming** | the general commencement sentence ("These Directions shall come into effect from 1 April 2027") is in the future | findings are kept; the ticket says when it takes effect |
| ✅ **In force** | everything else | normal |

It also warns when a circular is 3 or more years old (measured from the latest "Updated as on" date for Master
Directions), when some paragraphs start later than the rest, and when no issue date can be found.
Body sentences such as "circular X stands withdrawn" are deliberately ignored, because live circulars say that about
*other* documents all the time.

<details>
<summary><b>What it cannot know</b></summary>

<br>

Whether a *newer* circular amended or replaced this one. It only sees the file it is given. A PDF downloaded before it was
withdrawn carries no stamp, and a 2009 circular may look fine while a 2023 Master Direction has replaced it. The age
warning is there for that case: confirm on rbi.org.in. Scanned stamps (images) are not read, and dates are read day-first
(03/04/2027 is 3 April).

</details>

---

## 📏 Measured results

Two layers are measured separately, because they fail in different ways.

### 1. The decision layer: plain code, tested exactly

`eval/judge_gold.json` holds **44 hand-labelled cases** (rule + bot setting → correct verdict): caps and floors at the
boundary, yes/no rules, list rules with aliases, optional rules, a permitted ceiling that is exceeded, type mismatches, dates, and "setting owned by another bot".
The expected answers were written from the rules before running the code.

```bash
python eval_judge.py        # 44/44 correct, with per-status precision/recall and every miss listed
```

Writing the set found real bugs, now fixed: Python treats `True == 1`, so a yes/no setting could pass a numeric rule. Those
pairs now go to *at risk* for a human. The set runs in CI (`tests/test_gold.py`), so a change that flips any verdict fails the build.

### 2. The extraction step: the AI reading the circular

`eval/extract_gold.json` lists, for five real RBI circulars, the rules that **must** be found, the ones that are
acceptable, and the things that must **never** be reported (commencement wording, legal-powers boilerplate, and the *old*
value that a circular replaces, such as the 5.25 repo rate or the USD 100 million limit).

```bash
python eval_extract.py --repeat 3     # needs GROQ_API_KEY; or Actions > "Measure rule extraction" > Run workflow
```

| | Required rules found | Must-not violations |
|---|---|---|
| Keyword rules only (no AI) | 0 / 11 | 0 |
| First measurement (AI) | 58% (7 of 12 required rule-hits per run, varying run to run) | 0 |
| After fixing what the measurement exposed | **11 / 11 in 3 of 3 runs** | 0 |

The first run found two real problems: rate-change circulars were silently skipped because they contain no "shall" or
"must", and the AI missed the FPI extension about two times in three. Both are fixed and covered by tests.

**How to read this honestly:** the five circulars are short, and the prompt was tuned on them, so 11/11 is a best case. A
fair number needs circulars the prompt has never seen. The runner repeats each circular because the AI's answers vary
between runs, and reports a hit rate per rule so a rule found only some of the time cannot hide.

<details>
<summary><b>The optional LoRA extractor (proof of concept)</b></summary>

<br>

A small model (Qwen2.5-0.5B-Instruct + LoRA) that turns one clause into structured obligations, so extraction can run
locally and cheaply instead of calling an LLM.

1. `distill.py`: Groq proposes labels for every clause in `circulars/` (resumable, rate-limit aware).
2. `review_candidates.py`: each proposal is accepted, fixed or rejected. Only reviewed rows become training data. (In the
   reported run the review was done by Claude, an LLM, not by a human compliance expert.)
3. `build_lora_data.py`: builds train/test, **holding out whole circulars** so the test measures generalisation,
   with leakage and duplicate guards. Fewer than 4 circulars means no test set (it will not fake one).
4. `train_lora.py`: LoRA fine-tune on a free Colab T4 (loss on the JSON completion only).
5. `evaluate.py`: keyword baseline vs Groq zero-shot vs the LoRA model on the held-out circulars.

Run it all from `RegDrift_LoRA_Train.ipynb`.

First proof-of-concept run: 11 real RBI circulars, 33 clauses, 10 of which carry a checkable rule. Held-out test:
3 whole circulars never seen in training (8 clauses, **only 1 contains a rule**).

| Extractor | Detection F1 | Precision | Recall | Exact match | Content match |
|---|---|---|---|---|---|
| Keyword baseline | 0.00 | 0.00 | 0.00 | 0.88 | 0.88 |
| Groq LLM (zero-shot) | 1.00 | 1.00 | 1.00 | 0.88 | 0.88 |
| LoRA-tuned Qwen2.5-0.5B | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 |

The test set has 8 clauses and a single positive, so every number is one clause away from changing. This shows the
train/evaluate pipeline works end to end. It does **not** show that the small model beats Groq or generalises. The held-out
KYC circular is worded almost exactly like six training circulars, and the labels were reviewed by an LLM, not a human
compliance expert. Next step for a meaningful number: circulars on other topics, with at least 30 rule-bearing clauses in the test set.

</details>

---

## 📈 Project pulse

<img src="docs/activity.svg" alt="Commits per week, drawn from git history" width="100%">

<sub>Drawn from this repository's own git history by <code>tools/make_metrics.py</code> and refreshed every Monday by a GitHub Action, with no outside service involved.</sub>

---

## 🚀 Run it

**No install:** *GitHub Actions → RegDrift → Run workflow.* Pick a circular (or the folder `circulars/`), optionally *dry run*
or *fail on high* (a compliance gate that fails the run on any violation). Reports are uploaded as an artifact.
Or open `RegDrift_Colab.ipynb` in Colab.

**Locally:**

```bash
pip install -r requirements.txt
python regdrift.py circulars/rbi_fx_derivatives_2026-10-10.pdf --dry-run
python -m unittest discover -s tests
```

Add free keys to switch on the LLM and ticketing (see `.env.example`). With no keys everything still runs offline.

### 🔒 Running the AI inside the bank

A bank's bot settings are internal data. RegDrift can use a model the bank runs itself, so nothing leaves its network:
any OpenAI-compatible server (Ollama, vLLM, LM Studio, an internal AI gateway). Set `LLM_BASE_URL` and `LLM_MODEL`
and it is used instead of Groq.

```bash
ollama pull qwen2.5:7b-instruct
export LLM_BASE_URL=http://localhost:11434/v1 LLM_MODEL=qwen2.5:7b-instruct REGDRIFT_BOT_DATA=local-only
python regdrift.py circulars/rbi_fx_derivatives_2026-10-10.pdf --dry-run
```

Or everything in containers: `docker compose -f docker-compose.local-ai.yml up` (the app and Ollama on one private network).

`REGDRIFT_BOT_DATA=local-only` is the safety catch: bot names, descriptions and settings are never put in a prompt for
a model outside the bank's network (Groq, or any public address). Only the public circular text goes to such a model,
and the steps that need bot details run without the model, as they do offline. Every report's `llm` block records the
provider, model, host, whether it is on the bank's network, and whether bot details were sent, for the audit trail.
A host counts as the bank's network when it is `localhost`, a private IP address, a container name, or ends in
`.internal`/`.local`; `LLM_IS_LOCAL=1` vouches for any other internal name.

Small local models extract rules less reliably than large hosted ones: measure yours with `python eval_extract.py --repeat 3`
before relying on it. The arithmetic checks do not depend on the model at all.

### 🎫 Where tickets go

Fill in one tracker; `TICKET_BACKEND` picks one by name, and when it is unset the first complete one is used (so an
existing Jira setup keeps working unchanged). All of them de-duplicate on the ticket title.

| Tracker | Settings | Notes |
|---|---|---|
| Jira Cloud | `JIRA_URL`, `JIRA_EMAIL`, `JIRA_TOKEN`, `JIRA_PROJECT` | free plan works; API tokens expire, renew them |
| Jira Server / Data Center | the same plus `JIRA_DEPLOYMENT=server`, no `JIRA_EMAIL` | `JIRA_TOKEN` is a personal access token; uses REST API v2 |
| GitHub Issues | `GH_TOKEN`, `GH_REPO` (`GH_API_URL` for GitHub Enterprise) | in Actions set the repository variable `TICKET_BACKEND=github`; the built-in token is used |
| ServiceNow | `SN_INSTANCE`, `SN_USER`, `SN_PASSWORD` (`SN_TABLE`, default `incident`) | High findings get urgency 1 |
| E-mail | `SMTP_HOST`, `TICKET_EMAIL_TO` (+ port, user, password) | sent mail is remembered in a ledger (`TICKET_LEDGER`); it must survive between runs (the workflow caches it, the compose file keeps it on a volume) |

| Command | Purpose |
|---|---|
| `python regdrift.py <pdf/txt/folder> [--dry-run] [--fail-on-high] [--allow-withdrawn]` | analyse circulars |
| `python import_bot.py Config.xlsx --name KYC-Refresh-Bot --description "..."` | add or update a bot from a UiPath `Config.xlsx` (or a Name,Value CSV for other tools) |
| `python eval_judge.py` / `python eval_extract.py --repeat 3` | measure the decision layer / the extraction step |
| `python review.py` | approve or reject tickets; labels feed training |
| `python distill.py` · `review_candidates.py` · `build_lora_data.py` · `train_lora.py` · `evaluate.py` | LoRA pipeline |

### 🌐 Web app

Add a circular (PDF, text, or one of the bundled samples), see which bots are out of line, approve or dismiss each
finding, then download a CSV or create the tickets. Each finding shows a *drift line*: where the rule's limit is and
where the bot's setting actually sits. Long circulars show live progress ("section 4 of 9").

```bash
pip install -r requirements.txt -r requirements-web.txt
export GROQ_API_KEY=...            # optional; without it the keyword rules are used
uvicorn webapp.app:app --port 8000
```

<details>
<summary><b>Safe to host publicly, and how to deploy for free</b></summary>

<br>

- Checks never write to a tracker. Creating tickets is off unless the host sets `APP_ACCESS_CODE` **and** one tracker's variables,
  and the person must enter the code first.
- Only an uploaded file, pasted text, or a listed sample is read. The app never fetches URLs.
- Limits protect the free Groq quota: 10 checks per hour per visitor (`RATE_PER_HOUR`), 200 a day (`MAX_PER_DAY`),
  2 at once, 6 MB per file, and one time budget per check (`REGDRIFT_JOB_BUDGET`, 360 seconds by default).

On render.com choose **New → Web Service**, connect this repo, runtime **Docker**, free instance, and add `GROQ_API_KEY`
(plus, only if you want ticketing, one tracker's variables from the table above and `APP_ACCESS_CODE`). Free instances
sleep when idle, so the first visit can take about a minute. The samples the page offers are listed in `circulars/samples.json`.

</details>

### 👥 Team mode: sign-in, maker-checker, audit log

For a bank team the web app runs with personal accounts instead of one shared access code. It switches to this mode
by itself as soon as one account exists; in production also set `AUTH_MODE=users`, so an empty or missing database
can never reopen the app to everyone. Everything is kept in one SQLite file
(`DATABASE_PATH`, default `data/regdrift.db`); back it up like any other system of record.

| Role | Can do |
|---|---|
| Analyst | run checks, propose a ticket or a dismissal (a dismissal needs a written reason) |
| Compliance officer | everything an analyst can, plus approve or reject proposals, but **never their own**; read the audit log |
| Administrator | add, disable and re-enable accounts, reset passwords, read the audit log (does not run checks or approve) |

- **Maker-checker.** A ticket reaches the tracker only when a second person approves it. The direct "create tickets"
  route and the shared access code are switched off in this mode. If the tracker is down, the proposal stays waiting;
  if the server dies mid-decision, the proposal goes back to waiting after 5 minutes (logged), and a ticket that was
  already filed is recorded rather than filed again.
- **Audit log.** Sign-ins (and failed ones), checks with the circular's SHA-256, proposals, decisions, tickets, account
  changes and exports are appended to a log in which each entry carries a hash of the one before. The database refuses
  edits and deletions of that table, and if someone works around that, the check names the first entry that was changed
  or is missing. Set `AUDIT_KEY` to a long random secret so the hashes are keyed (HMAC-SHA256): without the key, nobody
  who can only edit the file can rebuild a consistent chain. Entries written before the key was set stay valid and
  are counted as unkeyed; a new key or a missing key shows up as a break, so keep the key with your other secrets. Officers and admins see the result on the **Audit log** tab
  and can download the whole log as JSON lines.
- **Accounts.** Passwords are stored as scrypt hashes, must be 12+ characters, and a temporary password must be changed
  at first sign-in. Five wrong passwords lock the account for 15 minutes; every failure gets the same message, and more than 20
  failures from one address in 15 minutes pause sign-in from there. Addresses come from the nearest proxy
  (`TRUST_PROXY`, default 1 hop as on Render or behind nginx; set 0 if the app is reached directly).
  Sessions are random tokens in an HttpOnly, SameSite=Strict cookie (Secure over HTTPS), end after 30 idle minutes or
  8 hours (`SESSION_IDLE_MINUTES`, `SESSION_HOURS`), and end at once when an account is disabled or its password reset.
  Every change request must carry an `X-RegDrift` header, which a page on another site cannot add.

```bash
python -m webapp.store add-user admin --role admin     # asks for a temporary password
python -m webapp.store add-user priya --role analyst
python -m webapp.store users
python -m webapp.store verify-audit                    # prints the head hash; keep a copy outside the server
python -m webapp.store export-audit > audit.jsonl
```

On a host without a shell (such as Render), set `REGDRIFT_ADMIN_USER` and `REGDRIFT_ADMIN_PASSWORD` once: the first
administrator is created at start-up if there are no accounts yet. Then remove the password variable and add the other
people from the **Users** tab. On Render's free plan the disk is wiped on every deploy, so for real use attach a
persistent disk and point `DATABASE_PATH` at it.

### 🤖 Automation: daily RBI feed and live UiPath settings

**Daily feed.** `python -m webapp.feed --loop 24` (or the `feed` service in `docker-compose.local-ai.yml`, or a cron
job running `python -m webapp.feed`) reads the RBI's published notifications feed, skips notices that mention none of your
bots' tags, analyses the rest, saves each as a check, and proposes tickets for the findings from the account
`system:scheduler`. A compliance officer approves them like any other proposal, so the schedule never files a ticket
by itself. Findings that already have a ticket in your tracker are not proposed again. On the first run only the newest
5 notices are analysed (`FEED_BACKFILL`), a failed notice is retried up to 3 times, and `--dry-run` shows what would happen.
The relevance filter is deliberately simple (a bot's tag has to appear in full in the notice): it saves AI quota and
errs towards analysing, and the analysis itself still decides whether a bot is affected.

**Live bot settings.** `python uipath_sync.py --map uipath_bots.json` reads Text, Integer and Boolean assets from the
UiPath Orchestrator folders listed in the map (see `uipath_bots.example.json`), updates each bot's settings in
`bots.json` and prints every value that changed. `--check` only reports (exit code 3 if anything differs), so it can run
on a schedule and alert you to drift. Credential assets are never read. Use a read-only "external application" and keep
its secret in the environment. Verify the scope name for your Orchestrator version (`UIPATH_SCOPE`); this connector has
been tested against recorded API responses, not a live Orchestrator.

<details>
<summary><b>Dashboard and Docker</b></summary>

<br>

Every command-line run also writes `reports/dashboard.html`, a self-contained page with severity counts and every finding
with its ticket key. Rebuild it from existing reports with `python dashboard.py`.

```bash
docker build -t regdrift .
docker run --rm -p 7860:7860 -e GROQ_API_KEY regdrift                      # web app
docker run --rm -e GROQ_API_KEY regdrift python regdrift.py circulars --dry-run   # command line
```

</details>

---

### 🔍 Review queue: findings a person should check first

A finding is marked **Needs review**, with the reason, when the evidence behind it is weak: no bot setting matches the rule, the setting was matched by a similar name, the rule's number, date, list item or much of its wording is not in the circular, or keyword rules had to be used. These are checks on the text and the settings. They cannot catch a rule that was misread using words and numbers that appear anywhere in the circular, and a circular with no flag is not proof that nothing was missed.

- **Command line and GitHub Actions:** flagged findings are shown as `HELD FOR REVIEW` and no ticket is filed. To release one, run the circular in the web app and approve it there. In a terminal, `REGDRIFT_HOLD_UNSURE=0` files them anyway, with the reasons written in the ticket; the GitHub workflow always holds and shows a warning on the run page.
- **Web app and team mode:** the flag is shown beside the finding. A person still approves every ticket.

This changes behaviour: Medium findings judged only from a bot's description used to be filed automatically and are now held.

### 📐 Measuring accuracy on unseen circulars

```bash
python collect_holdout.py                              # download recent RBI notifications and zip them
python eval_extract.py --gold eval/holdout/gold.json   # score them, once the rules are labelled by hand
```

`eval_extract.py` reports **recall** (required rules found) and **precision** (reported rules that match a label, counted only on circulars marked `complete`). No precision or recall figure for unseen circulars has been measured yet.

## 🗂️ Project layout

```
regdrift.py            pipeline + CLI (LangGraph graph, validation, retries, time limit, AI provider + data policy, reports)
ticketing.py           where tickets go: Jira Cloud/Server, GitHub Issues, ServiceNow, e-mail
docker-compose.local-ai.yml   the app plus a private Ollama model, nothing sent outside
webapp/                web app: app.py (Starlette API), store.py (accounts, approvals, audit log; admin CLI),
                       static/ (hand-written HTML, CSS, JS)
eval_judge.py          scores the decision layer against eval/judge_gold.json
eval_extract.py        scores the extraction step against eval/extract_gold.json
eval/                  hand-labelled sets, and the circular texts they refer to
tools/make_metrics.py  draws docs/activity.svg from git history
dashboard.py           reports/*.json -> reports/dashboard.html
import_bot.py          UiPath Config.xlsx / CSV -> bots.json
review.py              human review of tickets
distill.py  review_candidates.py  build_lora_data.py  train_lora.py  evaluate.py   LoRA pipeline
bots.json              demo bots (simulated)         circulars/   real circular PDFs
tests/                 unit tests, run in CI         docs/        images used by this README
.github/workflows/     run.yml (tests + pipeline), extract-eval.yml (measure extraction), pulse.yml (weekly chart)
```

---

## ⚠️ Limitations (read before relying on it)

- **The bots are simulated.** Their settings were written by hand to mirror the test circulars, so the headline results
  show the pipeline works, not that it generalises to your bank's automations. Test it on circulars you did not design for.
- **Extraction can be wrong.** LLM output is validated for shape, not truth, and the AI's answers vary between runs.
  Tickets are for a human to confirm. Rules the AI cannot tie to a bot setting never become a High on its word alone.
- **Local models are slower and smaller.** On a CPU a 7B model can take minutes per circular (raise `LLM_TIMEOUT` and
  `REGDRIFT_JOB_BUDGET`), and its extraction quality has not been measured here; run `eval_extract.py` on yours.
- **Free tiers.** Groq's rate limits apply (handled with backoff and a time limit); a very long circular may be only
  partly read, and the page says so. Colab sessions disconnect (progress is saved to Drive).
- **Bot ingestion.** `import_bot.py` reads the UiPath REFramework `Config.xlsx` layout and generic Name,Value CSVs; it was
  tested on generated files, not a real production export. It does not parse Blue Prism release files; export the bot's
  environment variables to CSV instead.
- **Value matching is heuristic.** List values are compared ignoring case, plurals and acronyms (so "Foreign Portfolio
  Investors" matches `FPI`), but unrelated synonyms (e.g. FII vs FPI) are not matched and would show as a gap.
- **Rules need a matching setting.** If a rule maps to a setting that some bot owns, only bots with that setting are
  judged. If no bot owns the setting, related bots are flagged *at risk* (never High) for manual review.
- **Scanned PDFs** (images) need OCR first; text-based PDFs only.
- **LoRA quality scales with reviewed data.** A few dozen examples gives a proof of concept, not a production model.
- **Team mode covers the web app.** The scheduled command-line run (GitHub Actions) still files tickets directly; for
  maker-checker on everything, run it with `--dry-run` or `TICKET_BACKEND=none` and act through the web app. The audit
  chain shows changes and gaps, but cutting entries off the end is only caught if you kept an earlier head hash
  (`verify-audit` prints it). One SQLite file suits one server with one worker process (the default); several servers or workers would need a
  shared database. The public demo (no accounts) stores nothing on disk.
- Not legal or compliance advice. Always confirm circulars at rbi.org.in.

## 🔐 Security

Secrets come from environment variables or repository secrets only and are never logged or committed (`.env` is
git-ignored). With `REGDRIFT_BOT_DATA=local-only`, bot details never reach a model outside the bank's network, and
each report records what was sent where. In team mode, see the account and audit-log notes above. The workflows pass inputs through environment variables, not shell interpolation.

## 📄 License

MIT. See [`LICENSE`](LICENSE).

<div align="center">
<sub>Built with LangGraph · ChromaDB · Groq · Starlette · Jira / GitHub / ServiceNow, on free tiers only.</sub>
</div>
