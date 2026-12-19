# Country Park Health & Fitness Club Assistant

A Telegram assistant for **Country Park Health & Fitness Club**. Guests, members and the club manager talk to it in
free English chat; an agent understands the request, and deterministic business logic validates and executes it.

Built with **LangChain** + **LangGraph**, **Ollama** (`qwen2.5:7b` + `nomic-embed-text`), **ChromaDB**, **FastAPI**,
**SQLAlchemy / SQLite**, **Google Calendar API**, **SMTP**, **python-telegram-bot** and **Docker Compose**.

> ⚠️ **Not production-hardened.** This is a demo/portfolio deployment: service ports are published on the host, SQLite
> is the database, there is no TLS between containers and no rate limiting beyond the email-code limits. The bot and
> backend share a secret (`X-Internal-Token`), but do not expose this stack to the internet as-is.

## What it can do

The keyboard has only "hat" buttons — **👤 Guest**, **🔑 Member**, **🛠️ Admin** (shown only to the club manager's
Telegram account) and **🚪 Log out**. Everything else is free chat; questions come with answer buttons (choices,
Yes / No). Every action that changes something asks for confirmation first.

| Mode | Capabilities |
|------|--------------|
| 👤 Guest | Questions about the club (RAG over the policy PDF) · open a new plan (email code + health declaration) · sign in with a member ID · recover a lost member ID |
| 🔑 Member | Questions · 14-day class schedule · plan status · book / cancel a class · request a freeze or unfreeze (optional photo/document) · withdraw a pending request · cancel the plan |
| 🛠️ Admin | Questions · schedule with bookings · add / edit / cancel classes · class roster · pending requests with Approve / Decline · sync the Google calendars for a month (chat or 🔄 Sync Calendar) |

Examples: *"What time do you open on Friday?"*, *"Book class 12"*, *"Freeze my plan from 2027-03-10 for 14 days"*,
*"Move class 12 to 2027-03-18 19:00"*, *"Approve FRZ-1A2B3C4D"*.

Freeze and unfreeze requests are **human-in-the-loop**: each request waits in its own LangGraph thread until the club
manager decides from an instant Telegram card. The member gets the decision by email and Telegram.

All club rules live in [`app/policy.py`](app/policy.py) and are published in
[`data/country_park_club_policy.pdf`](data/country_park_club_policy.pdf), which is generated from the same module.

## Architecture

![System architecture](docs/architecture.png)

Four containers run under Docker Compose: `telegram-bot`, `backend` (FastAPI, the agent, the business logic and a
maintenance thread), `ollama` (the local LLM and embeddings) and `chromadb` (the policy vector store).

Every message follows the same path:

1. **`telegram-bot`** forwards the message to the backend (`POST /chat`, authenticated with `X-Internal-Token`).
2. **The chat graph (LangGraph)** handles it in three nodes: `route` (session checks and buttons, no LLM),
   `understand` (the LLM returns the intent and the stated values as structured output; roles are checked in code)
   and `flow_step` (a deterministic flow collects and validates the values and asks Yes / No).
3. **A LangChain tool** performs the action through the **business services**, which check every rule again, commit
   to SQLite and only then update Google Calendar, email and Telegram.
4. The reply returns the same way. The LLM never writes a reply: replies come from templates, tool results and
   service messages, and policy answers are quoted word for word from the PDF.

The full design (layers, the life of a message, state and persistence, security) is in
[Documentation.md](Documentation.md#1-architecture).

## How it works

* **RAG:** the policy PDF is read with `pdfplumber` (each table row becomes a line that names its columns), split
  into whole sentences, embedded with `nomic-embed-text` and stored in ChromaDB. Retrieval is hybrid (embeddings
  fused with keyword matching). An **LCEL chain** numbers the retrieved sentences, the model returns the numbers
  that answer (Pydantic structured output), and the reply **quotes those sentences word for word**, so a policy
  answer never contains a detail the policy does not state. It says so when the policy does not cover the question.
* **Agent and tools:** the LLM reads each message and returns a **Pydantic structured output** (`Understanding`): the
  chosen tool and the values the user stated. **16 LangChain tools** (`@tool`, each with a Pydantic schema) do the
  work: book and cancel classes, freeze requests, class management, Google Calendar sync, the policy search and more.
  Several call external APIs (Google Calendar, Telegram Bot API, SMTP).
* **Safety:** deterministic flows validate every value, enforce the role (guest / member / admin) and ask Yes / No
  before any change, and only then invoke the tool.

Details, decisions and challenges: [Documentation.md](Documentation.md).

## Quick start (Docker)

1. Copy `.env.example` to `.env` and fill in the Telegram bot token, the manager's Telegram user id, a random
   `INTERNAL_API_TOKEN`, SMTP and Google Calendar settings.
2. Put the Google service account key at `credentials/google_service_account.json` (share the club calendar with the
   service account). Without it, calendars are simply skipped.
3. Start everything:
   ```bash
   docker compose up -d --build
   ```
   The first start downloads the Ollama models (~5 GB). On every start the backend loads the chat model into
   memory before it reports healthy, and the bot starts after it, so the bot answers only once replies are fast
   (about 1-2 minutes after `up`). 16 GB RAM is recommended for `qwen2.5:7b`.
4. Open the bot in Telegram and send `/start`.

Set `DEV_MODE=true` to show email verification codes in the chat when SMTP is not configured.

## Regenerating the policy PDF and the diagram

```bash
pip install -r requirements-dev.txt
python scripts/build_policy_pdf.py              # data/country_park_club_policy.pdf, from app/policy.py
python scripts/build_architecture_diagram.py    # docs/architecture.svg (render it to PNG with any browser)
```

The PDF is generated from `app/policy.py`, so the rules the code enforces and the rules the assistant quotes come
from one source. The backend checks the PDF once at start-up and re-indexes it only if it changed (its SHA-256 is
stored with the index); after replacing the PDF, run `docker compose restart backend`.

## Project structure

```
app/
  policy.py            club rules: plans, hours, timetable, durations, limits (single source of truth)
  db/                  SQLAlchemy models and session (SQLite, WAL)
  services/            business logic: members, OTP, schedule, bookings, classes, freezes, calendar sync
  integrations/        SMTP, Telegram Bot API, Google Calendar, ChromaDB policy RAG
  agent/
    chat.py            the chat graph: route -> understand (LLM) -> flow_step
    understanding.py   intent + value extraction (Pydantic structured output) and the RAG chain (LCEL)
    tools.py           the agent's 16 LangChain tools
    flows/             deterministic guest / member / admin flows (ask, validate, confirm, call the tool)
    approvals.py       human-in-the-loop approval threads for freeze/unfreeze requests
  api.py               FastAPI backend for the bot (/chat, /requests/{id}/decision, /health)
  maintenance.py       background upkeep (expiry, seeding, monthly calendar sync, PDF index at start-up)
  runtime.py           wires the real integrations together
  bot.py               thin Telegram client
data/                  the club policy PDF (the RAG source)
docs/                  architecture diagram
scripts/
  build_policy_pdf.py            generates the policy PDF from app/policy.py
  build_architecture_diagram.py  generates docs/architecture.svg
```

See [Documentation.md](Documentation.md) for the technical design.
