# Deploy to a Linux server

This puts the whole backend on one server with Docker Compose:

- **Caddy** serves HTTPS on ports 80 and 443 and gets a Let's Encrypt certificate automatically.
- **api** is the FastAPI app. **worker** runs reminders, alerts, mail sync, the news digest and trips.
- **postgres** is PostgreSQL 16 with two roles. Migrations run as `personal_ai_agent_admin`; the app runs as `personal_ai_agent_app`, which can't change the schema.
- **migrate** applies database migrations on every start, before the API and worker start.
- **backup** dumps the database every night and keeps 14 days of dumps.

Only Caddy is reachable from the internet. The files are in `deploy/`.

## 1. What you need

- A server running Ubuntu 24.04 (or another Linux with Docker), with 2 vCPUs, 2–4 GB of RAM and 20 GB of disk. Any VPS provider works.
- A domain or subdomain for the API, for example `api.example.com`.
- An email provider for alerts and data exports (SMTP), for example Postmark, Amazon SES, Brevo or Mailgun.

## 2. Point the domain at the server

At your DNS provider, add an **A record** from `api.example.com` to the server's IPv4 address, and an **AAAA record** if it has IPv6. Wait until `ping api.example.com` shows the server's address. Caddy can't get a certificate before that.

## 3. Prepare the server

Sign in over SSH as a user with `sudo`, then:

```bash
# Firewall: SSH, HTTP and HTTPS only
sudo ufw allow OpenSSH && sudo ufw allow 80/tcp && sudo ufw allow 443/tcp && sudo ufw allow 443/udp
sudo ufw enable

# Automatic security updates
sudo apt update && sudo apt install -y unattended-upgrades git
sudo dpkg-reconfigure -plow unattended-upgrades

# Docker Engine and the Compose plugin (official convenience script)
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"   # then sign out and back in
```

## 4. Get the code

The repository is private, so give the server read-only access to it:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/personal_ai_agent_deploy -N ""
cat ~/.ssh/personal_ai_agent_deploy.pub
```

Add that public key on GitHub under **personal-ai-agent-backend → Settings → Deploy keys** (read-only), then:

```bash
cat >> ~/.ssh/config <<'EOF'
Host github.com
  IdentityFile ~/.ssh/personal_ai_agent_deploy
EOF
git clone git@github.com:Nandhu29696/personal-ai-agent-backend.git
cd personal-ai-agent-backend
```

## 5. Configure

```bash
deploy/scripts/init-env.sh api.example.com
```

This writes `deploy/.env.production` with new random database passwords, a JWT signing key and a token encryption key. The file is readable only by you, and git ignores it. Then open it (`nano deploy/.env.production`) and fill in:

- `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD` and `SMTP_FROM`, from your email provider. Set up SPF and DKIM for the sending domain as the provider describes. Email must work before people sign in with a password: a new browser or phone is confirmed from an emailed link to `WEB_BASE_URL` (already set to `https://` plus your domain). Without SPF and DKIM these emails tend to land in spam.
- `GOOGLE_WEB_CLIENT_ID` and `GOOGLE_WEB_CLIENT_SECRET`, if you use Google sign-in, Calendar or Gmail.
- `MICROSOFT_CLIENT_ID` and `MICROSOFT_CLIENT_SECRET`, if you offer Outlook mail (see step 7).
- `EXPO_ACCESS_TOKEN`, if you turned on enhanced push security in Expo.
- `LLM_*` and `WHATSAPP_*`, only if you use them.

**Save a copy of `deploy/.env.production` in your password manager.** Without `TOKEN_ENCRYPTION_KEY`, stored Google and Microsoft access can't be decrypted. Without the database passwords, restoring is harder.

## 6. Start

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.production up -d --build
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.production ps
curl https://api.example.com/health/db        # {"status":"ok"}
```

`migrate` should show `Exited (0)` and the other services `running`. The API and worker refuse to start if a production setting is unsafe; the reason is in `docker compose ... logs api`.

## 7. Point the app, Google and Microsoft at the server

- **App:** in personal-ai-agent-mobile's `eas.json`, set `EXPO_PUBLIC_API_BASE_URL` to `https://api.example.com` for the `preview` and `production` profiles. Then build: `npx eas-cli@latest build --profile preview --platform android` gives an APK you can install on any phone.
- **Google Cloud:** on the Web OAuth client, add the redirect URI `https://api.example.com/api/v1/integrations/google/callback`. `init-env.sh` already set the same value as `GOOGLE_INTEGRATION_REDIRECT_URI`.
- **Microsoft Entra (Outlook, optional):** in portal.azure.com → App registrations → New registration, choose "Accounts in any organizational directory and personal Microsoft accounts" and add the Web redirect URI `https://api.example.com/api/v1/integrations/microsoft/callback` (`init-env.sh` already set it as `MICROSOFT_INTEGRATION_REDIRECT_URI`). Under API permissions add the delegated Microsoft Graph permissions `offline_access`, `User.Read` and `Mail.ReadWrite`. Don't add `Mail.Send`: Personal AI Agent only saves drafts. Under Certificates & secrets create a client secret, and put the Application (client) ID and the secret in `MICROSOFT_CLIENT_ID` and `MICROSOFT_CLIENT_SECRET`. The secret expires (at most 24 months): set a reminder to renew it. Some work or school accounts need their administrator to approve the app first.
- **Google sign-in on the website:** on the same Web OAuth client, add your site (for example `https://example.com`) under **Authorized JavaScript origins**. Without it, Google's "Continue with Google" button shows an error. The website uses the same client ID as the apps (`EXPO_PUBLIC_GOOGLE_WEB_CLIENT_ID` = `GOOGLE_WEB_CLIENT_ID`).

## 8. Publish the website

The website and the API share one domain: the site at `/`, the API at `/api`. Caddy routes them, so no CORS setup is needed and the web sign-in cookie stays on one origin.

On your computer, in the mobile repository:

```bash
scripts/build-web.sh https://api.example.com      # your DOMAIN; builds dist/ for it
rsync -a --delete dist/ you@server:~/personal-ai-agent-backend/deploy/web/
```

The site is live straight away; there's no restart needed. Caddy serves the pages with a strict Content-Security-Policy, caches the hashed script files for a year, and sends every other path to the app, which shows its own 404 page for unknown ones. `robots.txt`, `sitemap.xml` and link-preview tags are generated for your domain.

On the website, sign-in uses a secure, httpOnly, same-site cookie instead of storing anything in the browser. The phone app is unchanged. Leave `REFRESH_COOKIE_DOMAIN` empty when the site and API share a domain, as here.

## Everyday operations

**Server settings without a restart:** in the app, Admin → Server settings changes the mail check interval, the default inbox days, how long news is cached, check intervals, assistant limits, AI time limits, approval expiry, trusted-device days, alert retries and how long data is kept. A saved value replaces the `.env` one within about 30 seconds in the API and the worker, and every change is in the activity log. "Use .env value" undoes it. Secrets, addresses and anything that needs a restart stay in `.env`.

All commands run in the `personal-ai-agent-backend` folder. To shorten them:

```bash
alias nv='docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.production'
```

| Task | Command |
|---|---|
| Status | `nv ps` |
| Logs | `nv logs -f api worker` (Caddy: `nv logs caddy`) |
| Deploy new code (takes a backup first) | `deploy/scripts/update.sh` |
| Back up now | `nv exec backup bash /backup-loop.sh --once` |
| Restore a backup | `deploy/scripts/restore.sh deploy/backups/personal-ai-agent-YYYYMMDD-HHMMSS.dump` |
| Restart | `nv restart api worker` |

**Backups** land in `deploy/backups/` on the same server. Copy them somewhere else too, or a lost server loses its backups. For example, a nightly cron job with `rclone copy deploy/backups remote:personal-ai-agent-backups` to object storage. Test a restore every few months.

**Monitoring:** add an uptime check on `https://api.example.com/health/db`, for example with UptimeRobot or Better Stack. Also watch the logs for `worker_job_failed` and `unhandled_error`.

**Scaling:** this runs one API process, because rate-limit counters live in memory. That is plenty for a personal assistant with many users. To run several API processes or servers, move the limits to a shared store (for example Redis) first.

## Troubleshooting

- **No certificate / browser warning:** DNS doesn't point at the server yet, or ports 80 and 443 are blocked (by `ufw` or your provider's firewall). Check `nv logs caddy`.
- **`Unsafe production settings: …`** in `nv logs api`: fix the setting it names in `deploy/.env.production`, then run `nv up -d`.
- **`migrate` exited with an error:** run `nv logs migrate`. The API stays stopped until migrations succeed.
- **Alerts by email don't arrive:** check the `SMTP_*` values and your provider's sending logs.
