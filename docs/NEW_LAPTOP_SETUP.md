# Personal AI Agent: set up on a new laptop

Written 2026-12-15. This guide takes you from an empty Windows laptop to the full project running: the API, the background worker, the website, the Android app and the voice assistant. It also explains how the project is organised, so you can carry on working.

It describes the project as it stands on the old laptop. Where something lives only on that laptop (secrets, your database), the guide says so, and what to copy.

---

## 1. The project at a glance

**What it is.** A personal assistant with agents for tasks, notifications, weather, email, news, travel and health. It also has an AI chat (the "assistant"), document upload with search (health, travel and personal papers, with OCR for scans), a voice assistant, and an admin area.

| Part | Stack | Repository |
|---|---|---|
| Backend | Python 3.12+, FastAPI, SQLAlchemy (async), PostgreSQL 16 with pgvector, Alembic | `personal-ai-agent-backend` |
| App and website | Expo SDK 58, React Native 0.88, TypeScript, Expo Router, React Query, Zustand | `personal-ai-agent-mobile` |
| AI model | Google Gemini through its OpenAI-compatible API | settings in `backend/.env` |

Both repositories are on GitHub under the account `Nandhu29696` (private):

- https://github.com/Nandhu29696/personal-ai-agent-backend
- https://github.com/Nandhu29696/personal-ai-agent-mobile

**Folder layout.** Keep the two repositories side by side in one folder. The folder itself is not a repository.

```text
Nivora AI/
├── backend/     personal-ai-agent-backend  (git repo)
├── mobile/      personal-ai-agent-mobile   (git repo)
├── docs/        user manual, deployment guide, images, Word build tools (NOT in git, see section 2)
└── infra/       (NOT in git)
```

**Ports used on your PC**

| Port | What |
|---|---|
| 8010 | Backend API (http://localhost:8010/docs) |
| 8081 | Expo / Metro (the website and the phone's JavaScript) |
| 5432 | PostgreSQL |
| 8025 and 1025 | Mailpit, the local mail catcher (web page and SMTP), optional |

---

## 2. Before you leave the old laptop

Some things are **not in GitHub**. Do this first, or you will lose them.

### 2.1 Commit and push your work

Check each repository for changes that were never committed:

```powershell
cd "D:\project\AI Modules\Nivora AI\backend"; git status
cd "D:\project\AI Modules\Nivora AI\mobile";  git status
```

If either lists changed files, commit and push them (`git add -A`, `git commit -m "..."`, `git push`). The mobile repository holds the reusable voice agent in `packages/voice-agent/`, so be sure it is pushed.

### 2.2 Copy what git deliberately ignores

Copy these to a USB drive or a private cloud folder. **Never** put them on GitHub.

| File | Why you need it |
|---|---|
| `backend/.env` | All the settings and secrets: database password, `JWT_SIGNING_KEY`, `TOKEN_ENCRYPTION_KEY`, the Gemini API key, Google client secret. |
| `mobile/.env` | The API address and the Google web client ID (public values). |
| A database dump (see 2.3) | Your accounts, tasks, documents and chats. |

> **Keep `TOKEN_ENCRYPTION_KEY` and `JWT_SIGNING_KEY` exactly as they are.** Google tokens and uploaded documents are encrypted with `TOKEN_ENCRYPTION_KEY`. A new key makes the old data unreadable, and a new `JWT_SIGNING_KEY` signs everyone out.

### 2.3 Dump the database

The old laptop runs PostgreSQL directly on port 5432 (database `personal_ai_agent`, user `postgres`). In PowerShell:

```powershell
cd "D:\project\AI Modules\Nivora AI\backend"
New-Item -ItemType Directory -Force "$HOME\Desktop\nivora-move" | Out-Null
& "C:\Program Files\PostgreSQL\16\bin\pg_dump.exe" -h localhost -U postgres -d personal_ai_agent -Fc -f "$HOME\Desktop\nivora-move\personal_ai_agent.dump"
```

Adjust the `PostgreSQL\16` part to your installed version. It asks for the database password from `backend/.env` (`DB_PASSWORD`).

Server settings that you changed in the app (Admin → Server settings, such as email) live in this database too, so they come across with the dump.

### 2.4 Folders that exist only in the workspace

These are in the parent `Nivora AI/` folder, outside both repositories, so they are not on GitHub:

- `docs/`: `USER_MANUAL.md/.docx`, `DEPLOYMENT_GUIDE.md/.docx`, `deployment-images/` and `tools/` (the scripts that build the Word files).
- `infra/`

Copy `docs/` (without `docs/tools/node_modules`) to your USB drive. Or, better, commit it into a repository so it is backed up.

### 2.5 Also note

- **Google Cloud project.** The sign-in clients live in Google Cloud, not on your laptop. A new laptop's Android build has a new debug signature (SHA-1), so add it to the Android OAuth client (see section 7).
- **Accounts you will need to sign in to** on the new laptop: GitHub, Google Cloud, Expo (`owner: nandhu29`, EAS project in `mobile/app.json`).

---

## 3. Install the tools

Use Windows 10 or 11. Install these in order. Versions are what the old laptop used.

| Tool | Version | Used for |
|---|---|---|
| Git | latest | Cloning and pushing. Run `git config --global user.name` and `user.email` afterwards. |
| Python | 3.12 or newer (3.13 works) | Backend |
| uv | latest (`winget install astral-sh.uv`) | Installs Python packages and runs commands |
| Node.js | 22 LTS | Mobile app and website |
| PostgreSQL 16 **with pgvector** | 16 | Database. Easiest: Docker Desktop (section 4.3). |
| Docker Desktop | latest | Runs PostgreSQL (with pgvector) and Mailpit. Needs WSL 2. |
| Tesseract OCR | 5.x | Reads text from scanned documents. Installs to `C:\Program Files\Tesseract-OCR`. Add the language data you need (English is included). |
| JDK | 17 | Android build. Set `JAVA_HOME`. |
| Android Studio or the command-line SDK | latest | Android build and `adb`. |

**Android SDK pieces.** In Android Studio's SDK Manager, or with `sdkmanager`:

- Platforms: **Android 36 and 37** (the app compiles against 37).
- Build-tools 36.x and 37.0.0, platform-tools (`adb`), and an NDK (27.x).
- CMake **3.22.1 and 3.31.6** (`sdkmanager "cmake;3.31.6"`).

Set the environment variables (the old laptop used `D:\dev\Android\sdk` and `C:\Program Files\Java\jdk-17`):

```powershell
[Environment]::SetEnvironmentVariable("ANDROID_HOME", "D:\dev\Android\sdk", "User")
[Environment]::SetEnvironmentVariable("JAVA_HOME", "C:\Program Files\Java\jdk-17", "User")
```

Add `%ANDROID_HOME%\platform-tools` to `Path`, then open a new terminal.

**Windows long paths** (needed by the Android native build). In an **administrator** PowerShell, then restart:

```powershell
New-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem" -Name LongPathsEnabled -Value 1 -PropertyType DWORD -Force
git config --global core.longpaths true
```

Check each tool:

```powershell
git --version; python --version; uv --version; node --version; npm --version; java -version; adb version; tesseract --version; docker --version
```

---

## 4. Get the code and the database

### 4.1 Clone the repositories

```powershell
mkdir "D:\project\AI Modules\Nivora AI"
cd "D:\project\AI Modules\Nivora AI"
git clone https://github.com/Nandhu29696/personal-ai-agent-backend.git backend
git clone https://github.com/Nandhu29696/personal-ai-agent-mobile.git mobile
```

The folder names `backend` and `mobile` matter: the docs and scripts use them. Another drive or path is fine, but keep it **short** (see the Windows path note in section 6.4).

Copy your saved `docs/` folder next to them if you want the manuals.

### 4.2 Put the old settings back

Copy `backend/.env` and `mobile/.env` from your USB drive into the new `backend` and `mobile` folders. If you do not have them, start from the examples (section 5.1).

### 4.3 Start PostgreSQL and Mailpit

The simplest way is Docker, because the image already has pgvector (needed from migration `0035`, which stores document embeddings):

```powershell
cd "D:\project\AI Modules\Nivora AI\backend"
docker compose -f infra/docker-compose.yml --env-file .env up -d postgres mailpit
docker compose -f infra/docker-compose.yml --env-file .env ps
```

The compose file reads `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_PORT` and `PERSONAL_AI_AGENT_APP_PASSWORD` from `backend/.env`. On the first start it creates the app role, the `personal_ai_agent_test` database used by the tests, and the `citext`, `pgcrypto` extensions.

> **If port 5432 is already taken** (for example by a PostgreSQL you installed on Windows), set `DB_PORT=5433` in `.env` and use that port everywhere. Or stop the other server.

*Alternative: your own PostgreSQL 16 server.* Install pgvector for it, create the databases `personal_ai_agent` and `personal_ai_agent_test`, and run `CREATE EXTENSION citext; CREATE EXTENSION pgcrypto; CREATE EXTENSION vector;` in both. Then skip the `postgres` service above.

### 4.4 Restore your data (optional but recommended)

Skip this if you want a fresh, empty database.

```powershell
# copy the dump into the container, then restore it
docker cp "$HOME\Desktop\nivora-move\personal_ai_agent.dump" personal-ai-agent-postgres:/tmp/pa.dump
docker exec personal-ai-agent-postgres pg_restore -U postgres -d personal_ai_agent --no-owner --clean --if-exists /tmp/pa.dump
```

(Use the `DB_USER` and `DB_NAME` from your `.env` if they differ.) If you restore, run the migrations in section 5.3 afterwards to bring the schema up to date.

*No dump?* The backend repository's `backups/` folder holds older backups from 2026-12-02 and 12-03. They work as a fallback, but see "Open items" about that folder.

---

## 5. Backend: configure and run

### 5.1 The `.env` file

`backend/.env` is private and ignored by git. A new one starts from the example:

```powershell
cd "D:\project\AI Modules\Nivora AI\backend"
Copy-Item .env.example .env
```

The important settings (names only; never commit values):

| Setting | What it does | Local value on the old laptop |
|---|---|---|
| `APP_ENV` | `local` allows dev sign-in. `staging` or `production` refuses unsafe settings. | `local` |
| `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` | PostgreSQL connection | `localhost`, `5432`, `personal_ai_agent`, `postgres` |
| `PERSONAL_AI_AGENT_APP_PASSWORD` | Password of the limited database role (Docker creates it) | set your own |
| `POSTGRES_TEST_DB` | Test database; the tests empty it, so keep it separate | `personal_ai_agent_test` |
| `JWT_SIGNING_KEY` | Signs login tokens. Long and random. | keep the old value |
| `TOKEN_ENCRYPTION_KEY` | Encrypts Google tokens and uploaded documents | **keep the old value** |
| `AUTH_DEV_LOGIN_ENABLED` | "Dev sign-in" button, local only | `true` |
| `CORS_ALLOWED_ORIGINS` | Websites allowed to call the API | `http://localhost:8081,http://localhost:19006` |
| `ADMIN_EMAILS` | Verified emails that become admin | yours |
| `GOOGLE_WEB_CLIENT_ID`, `GOOGLE_WEB_CLIENT_SECRET` | Google sign-in, Calendar, Gmail | from Google Cloud |
| `LLM_BASE_URL` | AI endpoint | `https://generativelanguage.googleapis.com/v1beta/openai` |
| `LLM_API_KEY` | Gemini API key | secret |
| `LLM_MODEL_FAST`, `LLM_MODEL_GENERAL`, `LLM_MODEL_ASSISTANT` | Chat models | `gemini-3.5-flash-lite` |
| `LLM_EMBEDDING_MODEL`, `LLM_EMBEDDING_DIMENSIONS` | Document search by meaning | `gemini-embedding-001`, `768` |
| `TESSERACT_CMD`, `OCR_LANGUAGES` | OCR program path and languages | Tesseract install path, e.g. `eng` |
| `SMTP_*` | Outgoing email. Without it, mail goes to Mailpit (`localhost:1025`). | Mailpit, or settings in Admin → Server settings |

The full list, with comments, is in `.env.example`. Settings that an admin can change in the app (Admin → Server settings) are stored in the database and override `.env`.

**Check the AI connection** (prints no secrets):

```powershell
uv run python -m app.check_llm
```

### 5.2 Install the packages

```powershell
uv sync
```

This creates `backend\.venv` from `pyproject.toml` and `uv.lock`.

### 5.3 Create or update the database tables

```powershell
uv run alembic upgrade head
```

The newest migration is **`0035_document_embeddings`** (it needs pgvector). Run this again whenever you pull code that adds a migration. Check with `uv run alembic current`.

### 5.4 Run the API and the worker

Two terminals, both in `backend`:

```powershell
uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8010    # the API
uv run python -m app.worker                                           # reminders, email sync, alerts, news, brief
```

Open http://localhost:8010/docs to see the API and http://localhost:8010/health/db to test the database. Restart the worker after changing `.env`: it reads settings at start.

### 5.5 Create an admin and sign in

```powershell
uv run python -m app.admin create-admin you@example.com    # prints a temporary password once
uv run python -m app.admin list
uv run python -m app.admin set-password you@example.com
```

Or use "Dev sign-in" on the login page (local only).

### 5.6 Tests

```powershell
uv run ruff check .
uv run pytest -q
```

The database tests run against the `personal_ai_agent_test` database and **skip with a reason** when it is not reachable (for example when Docker is off). A run that says "34 skipped" is not a pass: start the database and run again. The last full run on the old laptop was 437 passed.

---

## 6. Mobile app and website: configure and run

### 6.1 The `.env` file

```powershell
cd "D:\project\AI Modules\Nivora AI\mobile"
Copy-Item .env.example .env
```

Only public values go here (everything starting `EXPO_PUBLIC_` is bundled into the app):

```text
EXPO_PUBLIC_API_BASE_URL=http://localhost:8010
EXPO_PUBLIC_GOOGLE_WEB_CLIENT_ID=<the Web OAuth client ID from Google Cloud>
```

Use `http://localhost:8010` for the website and for a USB phone (after `adb reverse`), `http://10.0.2.2:8010` for the Android emulator, or `http://<your PC's LAN IP>:8010` for a phone on Wi-Fi.

### 6.2 Install and run the website

```powershell
npm ci
npx expo start --web
```

Open http://localhost:8081. If it complains "EXPO_PUBLIC_API_BASE_URL must use https:// in release builds", you opened an exported bundle. Run `Remove-Item Env:NODE_ENV -ErrorAction SilentlyContinue` and start again with `npx expo start --web --clear`.

### 6.3 Checks

```powershell
npx tsc --noEmit        # types
npx expo lint           # lint
npx playwright install chromium     # once
npx playwright test                 # browser tests; they fake the API, so no backend is needed
npx playwright test voice.spec.ts   # a single file
```

The last full browser run on the old laptop was 170 passed, 9 skipped. Run big runs on their own: running other heavy jobs at the same time (an Android build, say) can make tests time out.

### 6.4 Build and run the Android app

The app uses native modules (speech recognition, Health Connect, Google sign-in, notifications), so Expo Go is not enough. You need a **development build**: a debug APK that loads the JavaScript from Metro on your PC.

```powershell
cd "D:\project\AI Modules\Nivora AI\mobile"
npx expo prebuild --platform android --no-install      # generates the android/ folder from app.json (it is not in git)
cd android
.\gradlew app:assembleDebug -PreactNativeArchitectures=arm64-v8a
```

The first build takes 10 to 20 minutes. The APK is at `android\app\build\outputs\apk\debug\app-debug.apk`. Install it, forward the ports and start Metro:

```powershell
adb devices                       # the phone must say "device", not "unauthorized"
adb install -r android\app\build\outputs\apk\debug\app-debug.apk
adb reverse tcp:8010 tcp:8010     # phone localhost:8010 -> your PC's API
adb reverse tcp:8081 tcp:8081     # phone -> Metro
cd ..; npx expo start             # then open the app on the phone
```

Run both `adb reverse` commands again each time you reconnect the cable. Rebuild the APK only after adding or removing a package with native code (or changing `app.json` plugins). JavaScript changes load live.

- Use `-PreactNativeArchitectures=arm64-v8a` for modern phones; add `,armeabi-v7a` for old 32-bit ones. On a phone, `adb shell getprop ro.product.cpu.abi` tells you.
- Turn on **USB debugging** (Developer options) on the phone and tap **Allow** when it asks.

**Windows "Filename longer than 260 characters" error.** The native C++ build creates very long file names. The project handles this:

- `mobile/plugins/with-short-cxx-path.js` (listed in `app.json`) moves the C++ build output to `D:\.cxx` (the root of the same drive) and makes the app module use CMake 3.31.6, whose `ninja` 1.12 supports long paths. It is written into `android/build.gradle` every time you run `expo prebuild`, so there is nothing to redo.
- It needs **Windows long paths on** and **`cmake;3.31.6` installed** (section 3). Keeping the project path short also helps.
- Running Gradle from a `subst` drive letter does **not** work (Expo resolves it back to the long path).

**Google sign-in on the phone.** Add this build's SHA-1 to the **Android** OAuth client in Google Cloud (package `com.personalaiagent.app`). Get it with:

```powershell
cd android; .\gradlew signingReport
```

Google sign-in needs the Web client ID in `mobile/.env`, and the website also needs `http://localhost:8081` under Authorized JavaScript origins.

### 6.5 Release builds (later)

`eas.json` has `development`, `preview` (installable APK) and `production` (Play Store bundle) profiles. Replace the placeholder API URLs in it first. Release builds refuse a non-HTTPS API address on purpose. `scripts/build-web.sh https://your-domain` builds the website for hosting.

---

## 7. Project structure

### 7.1 Backend (`backend/`)

```text
app/
  main.py            the FastAPI app and routers
  worker.py          background jobs (reminders, alerts, email sync, weather, news, brief, travel)
  admin.py           command-line admin tool (create-admin, grant, revoke, set-password)
  seed.py, check_llm.py
  api/v1/            one file per area: auth, tasks, chat, documents, health, email, news,
                     travel, weather, notifications, admin_*, me, ...
  agents/            supervisor and the specialist agents
  assistant/         the AI chat: engine.py (prompt, tool loop, streaming), tools.py (what the
                     assistant can look up or do), brief.py (morning brief), rules.py
  documents/         upload, extract.py (text), ocr.py (Tesseract), chunk.py, embedding.py,
                     search.py (embeddings with BM25 fallback), secure.py (encryption)
  services/llm.py    the model gateway (OpenAI-compatible; Gemini works, including thought signatures)
  auth/              passwords (Argon2id), Google sign-in, MFA (TOTP), sessions, roles, email verify
  health/, weather/, news/, travel/, email_agent/, notifications/, integrations/ (Google, Microsoft)
  core/              config.py (all settings), database, security, rate limiting, mailer, logging
  models/            SQLAlchemy tables
migrations/versions/ Alembic migrations (0001 ... 0035)
tests/               pytest suite (about 40 files)
deploy/              production stack: Caddy (HTTPS), API, worker, PostgreSQL, backups, scripts
infra/               local Docker Compose (PostgreSQL + pgvector, Mailpit)
docs/                this guide, deploy.md, launch-checklist.md, privacy-policy.md
.github/workflows/   CI: lint, migrations, tests, dependency audit
```

### 7.2 Mobile (`mobile/`)

```text
src/app/                 screens (Expo Router). Every file is a route.
  login.tsx, index.tsx   public pages, plus about, privacy, terms, contact
  (app)/                 signed-in area: (tabs) Today/Tasks/Email/News/Travel, dashboard, assistant,
                         alerts, approvals, health/, settings, documents, admin, weather, trip/...
src/components/          shared UI. chat/ holds the assistant: chat-view, chat-panel, assistant-launcher
                         (the robot button), voice-assistant (connects the voice agent to this app)
src/core/                API client with token refresh, auth store, React Query hooks, chat streaming
                         (chat.ts), theme, config, storage
packages/voice-agent/    the REUSABLE voice agent (see 7.3). No app-specific code inside.
plugins/                 Expo config plugins (with-short-cxx-path.js)
e2e/                     Playwright tests; fake-api.ts fakes the whole API in the browser
assets/, public/         icons, web page template
app.json, eas.json       Expo and EAS configuration
android/                 generated by `expo prebuild`; ignored by git. Never edit by hand.
```

### 7.3 The voice agent (`mobile/packages/voice-agent/`)

A small package you can copy into any Expo app. You give it one function (the question in, the reply out) and it listens, shows the text, and reads the answer aloud. It has a language picker.

- `src/use-voice-agent.ts` is the logic (listening, thinking, speaking). `src/voice-agent.tsx` is the floating mic button and card. `src/types.ts` holds the words and colours.
- This app connects it in `src/components/chat/voice-assistant.tsx`, which sends the question to the assistant chat (`streamChat`) with the chosen language. Languages offered: English, Tamil, Hindi, Telugu, Kannada, Malayalam. Edit the `LANGUAGES` list there.
- The backend chat accepts an optional `language` (for example `ta-IN`) and tells the model to reply in it.
- Speech to text uses the phone's own speech service (Google on Android), so the language may need downloading in the phone's settings. On the web it uses the browser's (Chrome and Edge; Firefox has none).
- Its own `README.md` explains how to reuse it in another app.

### 7.4 How a few things work

- **Sign-in:** email and password (Argon2id), or Google. Access tokens last 15 minutes. The refresh token lasts 30 days and rotates on every use. Optional MFA (authenticator app). On the web the refresh token is an httpOnly cookie.
- **Approvals:** an agent only proposes actions that change things (such as a reminder). Nothing happens until the user approves. The assistant chat can add and finish tasks and log health entries directly, and never sends email or pays.
- **The assistant chat:** `POST /api/v1/assistant/chat` streams Server-Sent Events. `assistant/engine.py` builds the prompt, calls the model with the tools in `assistant/tools.py`, and streams text and tool cards. An answer with no tool call is labelled "General answer".
- **Documents:** uploaded in Health, Travel or Personal sections (or Documents). Text is extracted (OCR for scans), split into chunks, encrypted at rest and searched by meaning (pgvector embeddings) with keyword search (BM25) as the fallback. The assistant's `search_documents` tool answers from them.
- **Worker:** a separate process that fires due reminders once, delivers notifications with retries, and does the periodic jobs. Without it, reminders never fire.

---

## 8. Everyday commands

| I want to... | Run |
|---|---|
| Start the database | `docker compose -f infra/docker-compose.yml --env-file .env up -d postgres mailpit` (in `backend`) |
| Start the API | `uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8010` |
| Start the worker | `uv run python -m app.worker` |
| Start the website and Metro | `npx expo start --web` (or `npx expo start` for the phone), in `mobile` |
| Update the database after a pull | `uv run alembic upgrade head` |
| Make a migration after changing models | `uv run alembic revision --autogenerate -m "what changed"` |
| Back up the database | `docker exec personal-ai-agent-postgres pg_dump -U postgres -d personal_ai_agent -Fc -f /tmp/pa.dump` then `docker cp personal-ai-agent-postgres:/tmp/pa.dump .` |
| Backend checks | `uv run ruff check . ; uv run pytest -q` |
| Mobile checks | `npx tsc --noEmit ; npx expo lint ; npx playwright test` |
| Stop the containers, keep the data | `docker compose -f infra/docker-compose.yml --env-file .env down` (never add `-v`, it deletes the database) |

---

## 9. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Many backend tests "skipped" | The test database is not reachable. Start PostgreSQL (Docker Desktop must be running) and run again. |
| `uv run alembic upgrade head` fails on `vector` | The database has no pgvector. Use the Docker image in section 4.3. |
| Assistant says it "couldn't reach the AI model" | Check `LLM_BASE_URL`, `LLM_API_KEY` and the model names in `.env`, run `uv run python -m app.check_llm`, then restart the API **and the worker**. |
| Old Google data unreadable, or everyone signed out | `TOKEN_ENCRYPTION_KEY` or `JWT_SIGNING_KEY` differs from the old laptop. Put the old values back. |
| App shows "Can't reach the server" on the phone | The API is not running, or you did not run both `adb reverse` commands after reconnecting. |
| Phone shows as `unauthorized` in `adb devices` | Unlock the phone and tap Allow on the USB debugging prompt. Not listed at all: try another cable or port. |
| Voice button missing, or voice does nothing | Metro is an old process started before the voice package was installed. Stop it and run `npx expo start` again. On the phone, check the microphone permission and the language download. |
| `Filename longer than 260 characters` | Section 6.4: long paths on, `cmake;3.31.6` installed, then run `expo prebuild` again. |
| "EXPO_PUBLIC_API_BASE_URL must use https://" in the browser | You loaded a production bundle. See section 6.2. |
| Port 5432 or 8081 already in use | Another PostgreSQL or Metro is running. Stop it, or change the port. |
| Google sign-in fails on the phone | The build's SHA-1 is missing from the Android OAuth client in Google Cloud. |

---

## 10. Open items (as of 2026-12-15)

Carry these forward. They are also in the project tracker.

1. **Database backups are on GitHub.** `backend/backups/` and `backend/docs/*.backup` were committed and pushed, and `.gitignore` does not exclude them. They contain real data. Check who can see the repository, remove them from tracking, add `backups/` and `*.backup` to `.gitignore`, and decide whether history needs cleaning (a separate, careful step).
2. **Run migration 0035** on every database (it adds document embeddings), then check that search by meaning works. The code is present, but it was not verified end to end.
3. **Run the full test suites again** (backend and browser). Only targeted tests ran after the Gemini, voice and language changes. The new backend language test (`test_the_chosen_language_is_asked_of_the_model`) has not run because the test database was off.
4. **Try the Android app and voice on a real phone.** The APK builds, but voice with real speech has not been tried.
5. **Try the deployment guide on a fresh server** (`docs/DEPLOYMENT_GUIDE.docx` in the workspace; not tested on a real VPS).
6. Fill in the privacy policy placeholders (for example how long the AI provider keeps data).
7. Minor: a flaky admin-search browser test, unused `GEMINI_*` lines in `.env`, and switching off the old Ollama server.

---

## 11. Other documents

- `backend/README.md`: feature list by phase, Google, Gmail and WhatsApp setup, the deploy overview.
- `backend/docs/deploy.md` and `deploy/`: put the stack on a server with HTTPS.
- `backend/docs/launch-checklist.md` and `privacy-policy.md`: what is left before launch.
- `backend/runapp.txt`: the older Windows start-up notes (this guide replaces them).
- `mobile/README.md`: app layout, USB phone steps, store builds.
- `mobile/packages/voice-agent/README.md`: reusing the voice agent in another app.
- Workspace `docs/` (not in git): `USER_MANUAL`, `DEPLOYMENT_GUIDE` (with screenshots), and the scripts that build the Word versions.
