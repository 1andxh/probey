# Probey

A lightweight uptime monitor that watches your URLs and records when they go down.

Probey checks each URL on its own interval, records whether it was up and how long it took to respond, and exposes the results through an API. The web frontend lives in [probey-frontend](https://github.com/1andxh/probey-frontend).

## How it works

You register a URL as a monitor. A background worker inside the API process repeatedly looks for monitors that are due, checks them concurrently, and saves each result as a probe. A check counts as up if the URL responds within 5 seconds with a status below 400.

Accounts use email and password or Google sign-in, with JWT access and refresh tokens. Email/password accounts must verify their email before they can use monitors.

## Features

- Monitors for `https` URLs, with check intervals from 10 seconds to 1 hour
- Uptime percentage, average response time, and recent check history
- Email/password and Google sign-in, with email verification and password reset
- Refresh token rotation
- Admin endpoints for platform stats and user management
- A public quick check for any URL, no account needed (5 requests per minute per IP)

## Stack

- **FastAPI**: API framework
- **PostgreSQL** with **SQLAlchemy 2.0** (async) and **Alembic** migrations
- **Redis**: revoked tokens and rate limiting
- **httpx**: URL checks
- **Authlib**: Google sign-in
- **FastAPI-Mail**: email
- **Sentry**: error reporting
- **uv**: dependency management

## Getting started

You need Docker with Docker Compose.

1. Clone the repository:

   ```bash
   git clone https://github.com/1andxh/probey.git
   cd probey
   ```

2. Create a `.env` file in the project root. These values start the API locally; replace the placeholders for email and Google sign-in to make those features work.

   ```ini
   ENVIRONMENT=development

   # Database and Redis (hostnames match docker-compose.yaml)
   POSTGRES_USER=probey
   POSTGRES_PASSWORD=probey
   DATABASE_URL=postgresql+asyncpg://probey:probey@db:5432/pulse_db
   REDIS_URL=redis://redis:6379

   # Secrets: use a different long random value for each
   JWT_SECRET=change-me
   MIDDLEWARE_SECRET=change-me
   EMAIL_SECRET=change-me
   PASSWORD_RESET_SECRET=change-me
   JWT_ALGORITHM=HS256

   # URLs, without a trailing slash
   API_URL=http://localhost:8000
   FRONTEND_URL=http://localhost:5173

   # Google sign-in
   GOOGLE_CLIENT_ID=your-client-id
   GOOGLE_CLIENT_SECRET=your-client-secret
   GOOGLE_REDIRECT_URI=http://localhost:8000/auth/callback/google

   # Email
   MAIL_SERVER=smtp.example.com
   MAIL_PORT=587
   MAIL_USERNAME=your-username
   MAIL_PASSWORD=your-password
   MAIL_FROM=noreply@example.com
   MAIL_FROM_NAME=Probey

   # Optional: leave empty to turn off error reporting
   SENTRY_DSN=
   ```

   To generate a secret, run `openssl rand -hex 32`.

3. Start the API, PostgreSQL, and Redis. Migrations run on startup.

   ```bash
   docker compose up --build
   ```

The API runs at <http://localhost:8000>, with interactive docs at <http://localhost:8000/docs>.

`ENVIRONMENT` defaults to `production`, which hides the API docs. Keep it set to `development` to see them locally.

## API overview

| Endpoints | Purpose | Access |
|---|---|---|
| `/auth/*` | Sign-up, login, tokens, email verification, password reset | Varies |
| `/monitors/*` | Create and manage monitors, view stats | Verified users |
| `/history/{monitor_id}/` | The latest 50 checks for a monitor | Verified users |
| `/admin/*` | Platform stats and user management | Admins |
| `/quick-check?url=` | Check any URL once | Public |
| `/health` | Worker and database status | Public |

## Development

Install [uv](https://docs.astral.sh/uv/), then run the tests and linter:

```bash
uv run pytest
uv run ruff check .
```

The tests use SQLite, but the app's settings must still load, so keep the `.env` file in place. If the tests fail with `No module named 'greenlet'`, which can happen on Apple silicon, run `uv run --with greenlet pytest`.

## Deployment

Every pull request and push to `main` runs the tests and linter. Pushes to `main` that pass are deployed automatically.
