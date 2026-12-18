# Local setup: backend with Docker, pgvector and the website

This guide takes a Windows laptop from nothing to the app running in a browser. It covers the database (Docker, with pgvector), the API and the website. For the Android app, see [NEW_LAPTOP_SETUP.md](NEW_LAPTOP_SETUP.md), section 6.4.

- **First time:** do Parts A to D in order.
- **Every day after that:** go straight to Part E.

Run every command in PowerShell.

## What runs where

```text
 Browser                 Your laptop                         Docker Desktop
┌──────────────┐        ┌──────────────────────┐            ┌──────────────────────────┐
│ Website      │ ─────> │ API (FastAPI)        │ ─────────> │ PostgreSQL 16 + pgvector │
│ port 8081    │        │ port 8010            │            │ port 5433                │
└──────────────┘        ├──────────────────────┤            ├──────────────────────────┤
                        │ Worker (optional)    │            │ Mailpit (test inbox)     │
                        │ reminders, email     │            │ ports 8025 and 1025      │
                        └──────────────────────┘            └──────────────────────────┘
```

Only the database and Mailpit run in Docker. The API, worker and website run directly on the laptop.

**Why port 5433?** This laptop already has PostgreSQL 15 on port 5432, and it has no pgvector. The project uses 5433 so the two don't clash.

## Progress on this laptop (17 December 2026)

| Step | Status |
|---|---|
| Code cloned, both `.env` files in place, `DB_PORT=5433` | Done |
| uv, backend packages (Python 3.13), website packages | Done |
| WSL and Docker Desktop installed | Done |
| Docker able to start containers | **Not working when last tried. Start at step 2.** |
| Tesseract (reads scanned documents) | Not installed, optional |
| Database started, data restored, migrations run | Not done |
| API and website started | Not done |

Steps 5 to 11 have not been run on this laptop yet, because they need Docker. The settings and commands were checked against the project's code.

---

## Part A: Install the tools

### 1. Install the programs

Open PowerShell **as administrator**:

```powershell
wsl --install --no-distribution
winget install Git.Git
winget install OpenJS.NodeJS.LTS
winget install Docker.DockerDesktop
winget install UB-Mannheim.TesseractOCR
```

Skip any you already have. Then open a **normal** PowerShell and install uv, which manages Python for the backend:

```powershell
winget install --id astral-sh.uv -e
```

**Restart the laptop.** Docker needs the restart, and new terminals need it to find the tools.

### 2. Set Docker to use WSL 2, then test it

1. Open Docker Desktop and go to **Settings > General**.
2. Choose the **WSL 2** engine. The exact wording depends on the version.
3. Click **Apply & restart** and wait until the engine is running.
4. Test it:

```powershell
docker run --rm hello-world
```

**You should see:** "Hello from Docker!" Don't continue until this works.

On this laptop, Docker was set to its own engine (`docker-vmm`), and every container hung without starting. Switching to WSL 2 is the suggested fix.

---

## Part B: Get the code and settings

### 3. Get the code

Skip this step if you already have both folders.

```powershell
cd "D:\Personal\New folder (2)\Personal AI"
git clone https://github.com/Nandhu29696/personal-ai-agent-backend.git
git clone https://github.com/Nandhu29696/personal-ai-agent-mobile.git
```

Keep the two folders side by side.

### 4. Set up the two `.env` files

**Best option:** copy both `.env` files from the old laptop, then change `DB_PORT` to `5433` in the backend one. Keep `TOKEN_ENCRYPTION_KEY` and `JWT_SIGNING_KEY` exactly as they were. With a different encryption key, your restored documents and Google tokens can't be read.

**Starting fresh:** copy the examples instead.

```powershell
cd "D:\Personal\New folder (2)\Personal AI\personal-ai-agent-backend"
Copy-Item .env.example .env
Copy-Item ..\personal-ai-agent-mobile\.env.example ..\personal-ai-agent-mobile\.env
```

Then set these in the backend `.env`:

| Setting | Value |
|---|---|
| `APP_ENV` | `local` |
| `DB_HOST` | `localhost` |
| `DB_PORT` | `5433` |
| `DB_NAME` | `personal_ai_agent` |
| `DB_USER` | `postgres` |
| `DB_PASSWORD` | A password you choose |
| `PERSONAL_AI_AGENT_APP_PASSWORD` | A second password you choose |
| `JWT_SIGNING_KEY` | A long random value (command below) |
| `TOKEN_ENCRYPTION_KEY` | A random key (command below) |
| `AUTH_DEV_LOGIN_ENABLED` | `true` |
| `CORS_ALLOWED_ORIGINS` | `http://localhost:8081,http://localhost:19006` |
| `LLM_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta/openai` |
| `LLM_API_KEY` | Your Gemini API key |
| `LLM_MODEL_FAST`, `LLM_MODEL_GENERAL`, `LLM_MODEL_ASSISTANT` | `gemini-3.5-flash-lite` |
| `LLM_EMBEDDING_MODEL` | `gemini-embedding-001` |
| `LLM_EMBEDDING_DIMENSIONS` | `768` (the database only accepts 768) |

Make the two random keys:

```powershell
uv run --no-project python -c "import secrets; print(secrets.token_urlsafe(64))"
uv run --no-project python -c "import secrets,base64; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"
```

Use the first for `JWT_SIGNING_KEY` and the second for `TOKEN_ENCRYPTION_KEY`.

In the website's `.env` (in `personal-ai-agent-mobile`), set:

```text
EXPO_PUBLIC_API_BASE_URL=http://localhost:8010
```

Never commit either `.env` file.

---

## Part C: Database with Docker and pgvector

Run everything in Part C from the backend folder:

```powershell
cd "D:\Personal\New folder (2)\Personal AI\personal-ai-agent-backend"
```

### 5. Start PostgreSQL and Mailpit

```powershell
docker compose -f infra/docker-compose.yml --env-file .env up -d postgres mailpit
docker compose -f infra/docker-compose.yml --env-file .env ps
```

**You should see:** `personal-ai-agent-postgres` as `healthy`. It can take a minute.

The image `pgvector/pgvector:pg16` already contains pgvector, so there is nothing extra to install. The first start also creates the test database and the limited app user.

### 6. Restore your data (optional)

Skip this step to start with an empty database. If you want your data, do it **now, before step 7**, while the database is still empty.

The 3 December backup was made with PostgreSQL 17 or newer, so PostgreSQL 16 can't read it directly. These commands convert it to plain SQL first. The original file is not changed.

```powershell
$work = "$env:TEMP\pa-restore"
New-Item -ItemType Directory -Force $work | Out-Null

# Convert the backup to SQL, leaving out lines PostgreSQL 16 may not understand
docker run --rm -v "${PWD}\backups:/b:ro" -v "${work}:/out" postgres:18-alpine sh -c "pg_restore --no-owner --no-privileges -f /out/full.sql /b/personal_ai_agent-20261203-174743.backup && grep -vE '^(SET transaction_timeout|.(un)?restrict )' /out/full.sql > /out/restore.sql"

# Load it. If anything fails, nothing is saved
docker cp "$work\restore.sql" personal-ai-agent-postgres:/tmp/restore.sql
docker exec personal-ai-agent-postgres psql -U postgres -d personal_ai_agent -v ON_ERROR_STOP=1 --single-transaction -f /tmp/restore.sql
```

**You should see:** no line containing `ERROR`.

The SQL files contain your real data, so delete them afterwards:

```powershell
docker exec personal-ai-agent-postgres rm /tmp/restore.sql
Remove-Item -Recurse -Force $work
```

### 7. Install the backend packages and create the tables

```powershell
uv sync --python 3.13
uv run alembic upgrade head
uv run alembic current
```

**You should see:** `0035 (head)`.

Run `alembic upgrade head` even if you restored a backup. It adds everything newer than the backup, including the vector column.

### 8. Check that pgvector is on

```powershell
docker exec personal-ai-agent-postgres psql -U postgres -d personal_ai_agent -c "SELECT extname, extversion FROM pg_extension WHERE extname = 'vector'"
docker exec personal-ai-agent-postgres psql -U postgres -d personal_ai_agent -c "SELECT count(*) AS chunks, count(embedding) AS with_vector FROM document_chunks"
```

**You should see:** one row for `vector`, then two counts.

How search by meaning works:

- When you upload a document, the app splits it into chunks. Gemini turns each chunk into 768 numbers (a vector), and pgvector stores them.
- A question is turned into a vector the same way, and pgvector finds the closest chunks.
- **Documents uploaded before migration 0035 have no vectors.** Keyword search still finds them. To search them by meaning, upload them again.

---

## Part D: Run the app

Use a separate PowerShell window for the API and for the website, and keep both open.

### 9. Check the AI connection, then start the API

```powershell
cd "D:\Personal\New folder (2)\Personal AI\personal-ai-agent-backend"
uv run python -m app.check_llm
uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8010
```

**Check these in a browser:**

- http://localhost:8010/health/db shows `{"status":"ok"}`
- http://localhost:8010/docs shows the list of API calls

If only `check_llm` fails, you can still start the API. The assistant and search by meaning won't work until it's fixed.

### 10. Start the website

In a second window:

```powershell
cd "D:\Personal\New folder (2)\Personal AI\personal-ai-agent-mobile"
npm ci
npx expo start --web
```

Open http://localhost:8081. You only need `npm ci` the first time, or after the packages change.

**If port 8081 is in use** (for example by your `spidy` project), use the other port the API allows:

```powershell
npx expo start --web --port 19006
```

Then open http://localhost:19006. Google sign-in only works there if you add that address in Google Cloud. Other sign-in methods don't need it.

### 11. Sign in and test

1. Click **Dev sign-in** on the login page. It works only on your laptop.
2. Upload a small text or PDF document.
3. Ask the assistant a question about it, using different words from the document.
4. Run the second command in step 8 again. `with_vector` should have gone up.

To make yourself an admin, run this in the backend folder. It prints a temporary password once:

```powershell
uv run python -m app.admin create-admin you@example.com
```

### 12. Start the worker (optional)

The worker sends reminders and syncs email. The app opens without it, but reminders won't arrive.

> **Before you start it:**
> - **Stop the worker on the old laptop.** Two workers on the same accounts can send everything twice.
> - **It can send real email.** The `.env` on this laptop uses Gmail. To catch all email in the local test inbox instead, add these lines to the backend `.env` and restart the API:
>
>   ```text
>   SMTP_HOST=127.0.0.1
>   SMTP_PORT=1025
>   SMTP_USERNAME=
>   SMTP_PASSWORD=
>   SMTP_STARTTLS=false
>   SMTP_SSL=false
>   ```
>
>   Email settings saved in the app (**Admin > Server settings**) replace these, and a restored backup may include some. Check there too. Caught email appears at http://localhost:8025.

Then start it:

```powershell
cd "D:\Personal\New folder (2)\Personal AI\personal-ai-agent-backend"
uv run python -m app.worker
```

---

## Part E: Everyday start and stop

Open Docker Desktop first and wait until it is running.

| Window | Folder | Command |
|---|---|---|
| 1. Database | `personal-ai-agent-backend` | `docker compose -f infra/docker-compose.yml --env-file .env up -d postgres mailpit` |
| 2. API | `personal-ai-agent-backend` | `uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8010` |
| 3. Website | `personal-ai-agent-mobile` | `npx expo start --web` |
| 4. Worker (optional) | `personal-ai-agent-backend` | `uv run python -m app.worker` |

The database command finishes by itself, so you can reuse that window.

**After pulling new code**, run this in the backend folder:

```powershell
uv sync --python 3.13
uv run alembic upgrade head
```

If the website packages changed, also run `npm ci` in the website folder.

**To stop:** press Ctrl+C in the API, website and worker windows. Then stop the database, in the backend folder:

```powershell
docker compose -f infra/docker-compose.yml --env-file .env down
```

Your data is kept. **Never add `-v`**: it deletes the database.

---

## If something goes wrong

| What you see | What to do |
|---|---|
| `failed to connect to the docker API` | Docker Desktop isn't running. Open it and wait. |
| Containers stay on `Created`, or Docker commands hang | Switch Docker to WSL 2 (step 2). |
| `Virtual Machine Platform` is not enabled | Run `wsl --install --no-distribution` as administrator, then restart the laptop. |
| `uv` or `docker` is not recognised | Close the terminal and open a new one. If that fails, restart the laptop. |
| `password authentication failed` | Docker keeps the password from its first start. Put that `DB_PASSWORD` back in `.env`. Also check that `DB_PORT` is `5433`. |
| `extension "vector" is not available` | The app is using the old PostgreSQL 15. Set `DB_PORT=5433` and check that the Docker database is running. |
| `unsupported version (1.16) in file header` | The backup is too new for that `pg_restore`. Use the commands in step 6. |
| The restore says a table `already exists` | The database wasn't empty. Nothing was changed. Back up anything you need before trying again with an empty database. |
| Website opens but can't reach the server | Check that the API window is running, and that the website address is `localhost:8081` or `localhost:19006`. |
| `must use https:// in release builds` | Run `Remove-Item Env:NODE_ENV -ErrorAction SilentlyContinue`, then `npx expo start --web --clear`. |
| Search finds only exact words | Run `uv run python -m app.check_llm`, check `LLM_EMBEDDING_MODEL`, then upload the document again. |
| Scanned documents aren't searchable | Install Tesseract. If it still isn't found, set `TESSERACT_CMD=C:\Program Files\Tesseract-OCR\tesseract.exe` in the backend `.env`. Restart the API and upload the document again. |
