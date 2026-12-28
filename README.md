# Personal AI Agent: backend

A personal AI assistant with six agents, coordinated by one supervisor:

| Agent | Does | Ships in |
|---|---|---|
| Task | Schedules, tasks, deadlines and reminders | Phase 1 |
| Notification | Alerts by push, email and WhatsApp, with quiet hours | Phase 1 (WhatsApp in Phase 3) |
| Weather | Forecasts and location-based weather alerts | Phase 2 |
| Email | Monitors, organises, summarises and drafts replies. Never sends | Phase 2 |
| News | Collects, categorises and summarises personalised news, with sources | Phase 3 |
| Travel | Destinations, budgets and itineraries. Never books or pays | Phase 4 |

This repository holds the API, the agents, the background worker and the local infrastructure. The phone app lives in [personal-ai-agent-mobile](https://github.com/Nandhu29696/personal-ai-agent-mobile). The full product plan is in [Personal_AI_Agent_Product_Plan.md](Personal_AI_Agent_Product_Plan.md).

Keep both repositories side by side, for example:

```text
Personal AI Agent/
├── backend/    this repository
└── mobile/     personal-ai-agent-mobile
```

## Repository layout

```text
app/          FastAPI API, auth, supervisor, agents and worker (Python 3.12, uv)
migrations/   Alembic database migrations
tests/        pytest suite (needs the local PostgreSQL test database)
infra/        Docker Compose for PostgreSQL 16 and Mailpit
deploy/       Production stack for one server: Caddy (HTTPS), API, worker, PostgreSQL, backups
docs/         Privacy policy draft and launch checklist
.github/      CI: lint, migrations, tests, dependency audit
```

## What works today

**Phase 0: foundation**

- Local PostgreSQL in Docker with two roles: `personal_ai_agent_admin` runs migrations, `personal_ai_agent_app` (used by the API and worker) can read and write data but cannot change the schema.
- Google sign-in: the app sends a Google ID token, the backend verifies it and issues its own 15-minute access token and a 30-day refresh token that rotates on every use. Reusing an old refresh token ends the whole session.
- Dev sign-in for local work without Google (only when `APP_ENV=local`).
- The agent contract for all six agents, plus a supervisor that routes requests to them.

**Phase 1: Task Agent and Notification Agent**

- Tasks with due dates and priorities, grouped by the user's local day (today, overdue, upcoming, someday, done).
- Approval engine: the Task Agent proposes a reminder (L2) and nothing happens until the user approves it. Each approval is tied to the exact details shown, expires after 72 hours, runs at most once, and becomes void if the details are edited. The minimum level for each action is set in code, so an agent can't lower it.
- Reminders, with undo before they fire. Completing a task cancels its reminders.
- Notification Agent: picks channels per agent (task reminders go by push and email by default), holds alerts during quiet hours in the user's time zone, and retries a failed channel with backoff without resending the ones that worked.
- Background worker that fires due reminders exactly once and delivers notifications.
- Channels: email (Mailpit locally), push through the Expo push service (FCM / APNs). WhatsApp arrives in Phase 3.
- Google Calendar (read-only): connect it from Settings, and today's events join tasks and reminders in the schedule. Only the `calendar.events.readonly` scope is requested. Google tokens are encrypted with AES-256-GCM and never sent to the app; events are read live and not stored. Revoked or expired access shows "Reconnect", and the rest of the schedule keeps working.
- Mobile: Tasks, Approvals, Alerts, Settings, Dashboard and Today use the live API.

**Phase 2: Weather Agent and Email Agent**

- Weather: saved places (search by town), current conditions, the next 12 hours and 5 days from Open-Meteo. The worker checks each place every 30 minutes and warns about heavy rain, strong wind, thunderstorms, snow and ice, once per warning per day, naming any task the weather clashes with. Thunderstorms and violent gusts break through quiet hours; everything else waits.
- Email: connect Gmail from Settings or the Email tab. The worker fetches the last 14 days, then only new mail, and stores sender, subject, snippet and labels, never message bodies, for 30 days. Mail is sorted into needs reply, bills, updates, low priority and other with rules that work without a model, and you get an alert when new mail needs a reply.
- Thread summaries and action items. Action items become task proposals that need your approval.
- Reply drafts: edit the draft in the app, then approve saving it to Gmail Drafts (L2). Personal AI Agent has no code that sends email, and the policy engine blocks send and forward actions.
- Model gateway for any OpenAI-compatible API (OpenAI, Ollama, LiteLLM, vLLM). Every reply is checked against a schema and retried once. Email text reaches the model only as marked untrusted data, and the model has no tools. Without a model, summaries show the latest messages and drafts start from a template.
- Document search uses pgvector embeddings when `LLM_EMBEDDING_MODEL` is configured, with BM25 keyword search as a fallback. Embeddings are stored in PostgreSQL; document text remains encrypted at rest.
- Mobile: Weather and Email screens use the live API.

**Accounts: email and password, plus Google**

- Create an account with email and password, or continue with Google. Passwords are hashed with Argon2id. Login errors are the same for an unknown email and a wrong password, and 5 failed attempts lock sign-in for 15 minutes.
- An email that already has an account can't be registered again. This prevents someone pre-registering your address and taking over a later Google sign-in.
- `POST /api/v1/auth/password` changes the password and signs out every other device.

**Phase 3: News Agent and WhatsApp**

- News: public RSS feeds from BBC, The Guardian, NPR, Al Jazeera and Ars Technica across 8 topics. The same story from several outlets is merged into one, with a link to every source. News isn't stored: the feeds are fetched when someone reads (the News page, the assistant, the brief, the digest) and kept in memory for `NEWS_REFRESH_MINUTES` (10 by default).
- Ranking for each user by topics and keywords, with muted words hidden. Stories that mention one of your saved places are flagged, for example "Mentions Leeds (Home)".
- Summaries come from the model gateway (written in the background after a fetch and remembered in memory), with feed text treated as untrusted, or from the best source snippet when no model is set up.
- Download: the News page saves the latest stories (for you, or one topic) as a PDF with links to the articles, through a link that works for 5 minutes.
- Daily digest at the time you choose, once per day, on the channels you route News to (email by default).
- WhatsApp: a third alert channel via Meta's WhatsApp Cloud API and approved templates. You verify your number with a 6-digit code first. Codes are stored hashed, expire after 10 minutes and allow 5 attempts. You can opt out at any time, which forgets the number.
- "What goes where" on the Alerts screen sends each agent's alerts to push, email and/or WhatsApp.
- Mobile: News and the Alerts WhatsApp setup use the live API.

**Phase 4: Travel Agent**

- Trips: search a destination, pick dates, travellers, a budget style (budget, mid-range, comfort) and interests. Up to 30 days per trip and 20 trips per account.
- Budget estimate: a low–high range for getting there (from the distance to your home place in Weather), stay, food, local transport and activities, scaled by a rough cost index for the country. Set the currency with `TRAVEL_CURRENCY` (GBP, EUR, USD, INR, AUD or CAD). These are estimates, not prices.
- Day-by-day plan: from the model gateway when it's set up (trip details are treated as untrusted, and a reply with the wrong number of days falls back), otherwise a template from your interests. Rainy days get an indoor option.
- Trip forecast from Open-Meteo once the trip is within 16 days; before that the app says when it will be available.
- Packing list: one L2 approval (`trip.packing_list`) that, once approved, adds a "Pack for <city>" task with the checklist plus to-dos (passport, insurance, booking) through the Task Agent. Nothing is added before you approve.
- Reminders (worker, every `TRAVEL_CHECK_MINUTES`): a week before (with what isn't booked yet), the day before (with the forecast), and severe weather on trip days. Each is sent once; changing the start date resets them.
- Booking handoff only: links open searches on Booking.com, Airbnb, Google Flights and Rome2Rio with your dates. You mark transport and stay as booked yourself. Personal AI Agent never books or pays; payments stay on the blocked list.
- Destination ideas from a curated list, matched to your interests and the month.
- Mobile: the Travel tab, a new-trip screen and a trip screen (forecast, budget, plan, packing list, booking links). All six agents now use live data.

**Phase 5: hardening and launch prep**

- Rate limits per client IP on sign-in, registration, refresh, password change, WhatsApp codes, export and deletion, on top of the per-account password lockout. Set `TRUST_PROXY_HEADERS=true` only behind your own proxy.
- Security headers, a request ID on every response and log line, and generic error responses (details stay in the server log).
- Production safety check: with `APP_ENV=staging` or `production`, the API and worker refuse to start on example keys, dev sign-in, wildcard CORS or http URLs.
- Settings → Account: change password, email me a copy of my data (JSON, secrets excluded), sign out of all devices, and delete account (revokes Google access, then removes everything).
- Share a trip plan as text from the trip screen.
- Accessibility pass, EAS build profiles (in personal-ai-agent-mobile), and Python and npm dependency audits in CI.
- `docs/privacy-policy.md` (a draft to review) and `docs/launch-checklist.md` (what's left that needs you: hosting, Google verification, store listings).

**Phase 7: morning brief and standing rules**

- Morning brief: one message at your chosen local time (07:00 by default) combining all six agents: tasks due and calendar events, the weather and any warnings, email that needs a reply, top news, a trip in the next 14 days, and actions waiting for approval. It's built without a model. A failing source (for example Google being down) is left out instead of stopping the brief. Sent once a day, and skipped if the worker is more than 3 hours late. "Send me one now" in the app delivers straight away, even in quiet hours. Choose its channels under Alerts → What goes where (push and email by default).
- Standing rules, which only ever send you alerts:
  - recurring reminders ("every Friday at 17:00 remind me to plan the weekend");
  - weather watches, checked the evening before ("tell me if rain is forecast on Mondays and Wednesdays"; rain, snow, frost, heat or storm);
  - email watches ("tell me when email from my landlord arrives"; needs Gmail).
- Rules are typed in plain English. The model gateway turns the text into a draft when one is set up, with the text treated as untrusted; otherwise a built-in phrase parser does. The app shows what Personal AI Agent understood, and nothing is saved until you confirm. Up to 20 rules per account.
- API: `/api/v1/assistant/brief`, `/brief/now`, `/brief/settings`, `/rules`, `/rules/parse`. Worker jobs `rules` and `brief`.

**Users, roles and admin**

- Passwords live on `users` (`password_hash`, Argon2id; empty for Google-only accounts), along with the failed-attempt count and lock. Migration `0009` moved them from the old `password_credentials` table without changing any password.
- Roles: `roles` (`user`, `admin`) and `user_roles`. Every account gets `user`. `admin` comes from:
  - the CLI: `uv run python -m app.admin create-admin <email>` (creates the account with a temporary password, shown once), `grant <email>`, `revoke <email>`, `list`;
  - set/reset an existing account's password with `uv run python -m app.admin set-password <email>` (prompts without echoing the password, signs out active sessions);
  - another admin, in the Admin area;
  - `ADMIN_EMAILS` in `.env`, only for verified emails (Google sign-in).
- The server enforces the admin role on every `/api/v1/admin/*` route. Nobody can remove their own admin role or the last admin.
- Disabling an account signs it out everywhere and blocks sign-in and token refresh until it's enabled again. Role and account changes go to the audit log.
- The Admin area's Operations tab shows worker heartbeats, job timing and meaningful run history, searchable audit events, and failed/slow request logs. Job history is capped at 1,000 records per job and worker history at 50 processes; request logs are retained for 30 days and exclude query strings and request bodies. Raw SQL and bind values are never stored.
- The profile now has a phone number, and the user returned by sign-in and `/me` includes `roles`.

## Run it locally

You need Docker Desktop and [uv](https://docs.astral.sh/uv/). All commands run from this folder.

### 1. Configure

```bash
cp .env.example .env          # PowerShell: Copy-Item .env.example .env
```

Change the passwords and `JWT_SIGNING_KEY` in `.env`, and set the database parts: `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST` and `DB_PORT`. The app builds its connection from them; the local Docker Compose file also uses `DB_NAME`, `DB_USER`, `DB_PASSWORD` and `DB_PORT`. `POSTGRES_*` aliases remain supported by the app. Tests use `POSTGRES_TEST_DB` (default `personal_ai_agent_test`) on the same server; Docker creates that database automatically, while for your own PostgreSQL server create it once. Keep it separate from `DB_NAME`, because tests empty it.

You can use your own PostgreSQL 16 or later (create the database, then step 3), or the Docker one in step 2.

### 2. Start the local mail catcher (and, optionally, the Docker database)

```bash
docker compose -f infra/docker-compose.yml --env-file .env up -d mailpit
# Start PostgreSQL too when using the Docker database configured by DB_* in .env:
docker compose -f infra/docker-compose.yml --env-file .env up -d postgres
```

Every email Personal AI Agent sends locally lands in Mailpit: http://localhost:8025.

### 3. Run the API and the worker

```bash
uv sync
uv run alembic upgrade head
uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8010
```

In a second terminal, start the worker that fires reminders and sends alerts:

```bash
uv run python -m app.worker
```

Open http://localhost:8010/docs for the API, and http://localhost:8010/health/db to check the database. Port 8010 matches the app's default; if you use another port, change `EXPO_PUBLIC_API_BASE_URL` in the app's `.env` too. For a phone on USB, see the personal-ai-agent-mobile README (`adb reverse tcp:8010 tcp:8010`).

**Try the reminder flow:** in the app, add a task, tap its bell and choose "In 1 min (test)". Approve it on the Approvals screen. About a minute later the email appears in Mailpit and the alert shows on the Alerts screen.

### 4. Tests

```bash
uv run ruff check . && uv run pytest
```

Database tests use `TEST_DATABASE_URL` (the `personal_ai_agent_test` database) and are skipped if it isn't reachable.

## Google sign-in setup

1. In Google Cloud, create a project (for example `personal-ai-agent-dev`).
2. Under **Google Auth Platform**, set the audience to External, keep it in Testing and add your Google account as a test user. Add the scopes `openid`, `email`, `profile`.
3. Create OAuth clients:
   - **Web application.** Put its client ID in `backend/.env` as `GOOGLE_WEB_CLIENT_ID` and in `mobile/.env` as `EXPO_PUBLIC_GOOGLE_WEB_CLIENT_ID`. The secret goes only in `backend/.env` as `GOOGLE_WEB_CLIENT_SECRET`.
   - **Android**, package `com.personalaiagent.app`, with the SHA-1 from the app's development build (see the personal-ai-agent-mobile README).
4. Rebuild the development build and sign in.

Before an iOS build, add the iOS client and set `iosUrlScheme` on the `@react-native-google-signin/google-signin` plugin in the app's `app.json`.

## Google Calendar setup

1. In the same Google Cloud project, open **APIs & Services → Library** and enable the **Google Calendar API**.
2. Under **Google Auth Platform → Data access**, add the scope `https://www.googleapis.com/auth/calendar.events.readonly`.
3. On the **Web application** client, add the authorised redirect URI `http://localhost:8010/api/v1/integrations/google/callback`. Set the same value as `GOOGLE_INTEGRATION_REDIRECT_URI` in `backend/.env` (change the port if your API uses another one).
4. Make sure `.env` has `GOOGLE_WEB_CLIENT_ID`, `GOOGLE_WEB_CLIENT_SECRET` and `TOKEN_ENCRYPTION_KEY`. Without them, Settings shows Google Calendar as unavailable.
5. Google only accepts `localhost` (or HTTPS) as a redirect, so the phone's browser must reach your PC as `localhost`. On an emulator or USB phone, run `adb reverse tcp:<port> tcp:<port>`.
6. In the app, open **Settings → Google Calendar → Connect**.

While the Google project is in **Testing**, only listed test users can connect, and Google expires the access after 7 days. The app then shows "Reconnect".

## Gmail setup

1. In the same Google Cloud project, enable the **Gmail API**.
2. Under **Google Auth Platform → Data access**, add `https://www.googleapis.com/auth/gmail.readonly` and `https://www.googleapis.com/auth/gmail.compose`. Both are *restricted* scopes: in Testing mode only listed test users can connect and access expires after 7 days; a public launch needs Google's verification and a security assessment.
3. The redirect URI, `.env` values and `adb reverse` step are the same as for Google Calendar above.
4. Optional: set `LLM_BASE_URL` and `LLM_MODEL_GENERAL` in `.env` for real summaries and drafts. For a fully local model, run Ollama and use `http://127.0.0.1:11434/v1`.

## WhatsApp setup

1. In Meta for Developers, create an app with the **WhatsApp** product and note the **phone number ID** and a **permanent access token** (System User).
2. In WhatsApp Manager, create and get approval for two templates, each with one body variable `{{1}}`:
   - `personal_ai_agent_code`: "Your Personal AI Agent code is {{1}}. It expires in 10 minutes."
   - `personal_ai_agent_alert`: "{{1}}"
3. Set `WHATSAPP_PHONE_NUMBER_ID` and `WHATSAPP_ACCESS_TOKEN` in `.env` and restart the API and worker.
4. In the app: **Alerts → WhatsApp**, enter your number in international format, then type the code you receive.

Meta requires business verification before messaging numbers outside your test list, and each user must opt in, which the code step records.

**Free testing.** A new Meta app gets a free test number that can message up to 5 numbers you add in the app. That is enough to try verification, alerts and replies. Since 1 October 2026 each business number gets 1,000 free service replies a month (replies within 24 hours of the user's message); templates such as alerts and codes are charged per message. Check Meta's current pricing page before going live.

### Replies (STOP / START)

Users can reply to an alert. The webhook understands only fixed commands: **STOP** turns WhatsApp alerts off, **START** turns them back on, and anything else gets a short help reply. Replies are never passed to the AI assistant. Meta's WhatsApp Business terms (section 4.7) don't allow a general-purpose AI assistant on the platform, so chatting with the assistant stays in the app.

1. Choose a long random verify token, and copy the **App secret** from the Meta app (**App settings → Basic**).
2. Set `WHATSAPP_VERIFY_TOKEN` and `WHATSAPP_APP_SECRET` in `.env` and restart the API.
3. In the Meta app, open **WhatsApp → Configuration → Webhook**. Set the callback URL to `https://<your API host>/api/v1/webhooks/whatsapp`, enter the same verify token, save, then subscribe to the **messages** field.

Every delivery is checked against Meta's signature (`X-Hub-Signature-256`), and unsigned ones are refused. Replies go only to verified numbers, and each STOP or START is written to the audit log. Without both settings the webhook answers 404.

## Deploy to a server

[docs/deploy.md](docs/deploy.md) takes a fresh Ubuntu server to a running HTTPS API in about 15 minutes:

```bash
deploy/scripts/init-env.sh api.example.com        # writes deploy/.env.production with random secrets
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.production up -d --build
```

It runs Caddy (automatic Let's Encrypt HTTPS), the API, the worker, PostgreSQL with a least-privilege app role, migrations on every start, and nightly backups. `deploy/scripts/update.sh` deploys new code after a backup, and `deploy/scripts/restore.sh` restores one.

## Check the model gateway

After setting `LLM_*` in `.env`:

```bash
uv run python -m app.check_llm
```

It sends one made-up request and reports whether the reply matched the expected format, without printing the key or any user data.

## Database tasks

```bash
# New migration after changing models
uv run alembic revision --autogenerate -m "describe change"

# Backup and restore
docker exec personal-ai-agent-postgres pg_dump -U personal_ai_agent_admin -d personal_ai_agent_db -Fc -f /tmp/personal-ai-agent.dump
docker cp personal-ai-agent-postgres:/tmp/personal-ai-agent.dump ./backups/personal-ai-agent.dump

# Reset (deletes all local data)
docker compose -f infra/docker-compose.yml down -v
```

## Next

- Work through [docs/launch-checklist.md](docs/launch-checklist.md). After launch: Sign in with Apple (needed for iOS), more languages, and agents from the product plan's later phases.
