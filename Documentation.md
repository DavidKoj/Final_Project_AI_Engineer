# Technical Documentation — Country Park Assistant

## 1. Architecture

![System architecture](docs/architecture.png)

The diagram source is [`scripts/build_architecture_diagram.py`](scripts/build_architecture_diagram.py) (SVG:
[`docs/architecture.svg`](docs/architecture.svg)).

### 1.1 Containers

Docker Compose runs four containers on one internal network:

| Container | Image / entry point | Role | Persistent data |
|-----------|--------------------|------|-----------------|
| `telegram-bot` | project image, `python -m app.bot` | Receives Telegram updates (long polling) and forwards them to the backend | – |
| `backend` | project image, `uvicorn app.api:app` | FastAPI, the agent, the business logic and the maintenance thread | `db_data` volume (SQLite), `./data` (policy PDF), `./credentials` |
| `ollama` | `ollama/ollama` | Local LLM (`qwen2.5:7b`) and embeddings (`nomic-embed-text`) | `ollama_data` volume (models) |
| `chromadb` | `chromadb/chroma` | Vector store of the policy PDF | `chroma_data` volume |

The bot starts only after the backend reports healthy, and the backend reports healthy only after the chat model is
loaded into memory, so the first message is answered at normal speed.

### 1.2 Layers

Each layer calls only the layer below it:

1. **Telegram client** (`app/bot.py`) — a thin client with no business logic. It turns each text, photo, document or
   button press into `POST /chat` and shows the reply, with inline answer buttons when the agent asks a question.
   The manager's Approve / Decline buttons call `POST /requests/{id}/decision`. Every call carries the shared
   `X-Internal-Token`.
2. **API** (`app/api.py`) — FastAPI endpoints with Pydantic request/response schemas. Start-up (`lifespan`) creates the
   tables, builds the agent, loads the LLM and starts the maintenance thread.
3. **Agent** (`app/agent`) — two LangGraph graphs:
   * the **chat graph** (`route → understand → flow_step`), one checkpointed thread per Telegram user;
   * the **approval graph** (`notify_manager → wait_for_decision`), one thread per freeze / unfreeze request.

   The LLM is used only to classify a message and extract the values it states (structured output), and to choose
   which policy sentences answer a question. Deterministic **flows** collect and validate the values, enforce the
   role and ask for confirmation; then a **LangChain tool** performs the action.
4. **Business services** (`app/services`) — every rule of the club. A service checks the rules again at the moment of
   the action (time passes between the question and the "Yes"), writes to the database and commits.
5. **Integrations** (`app/integrations`) — SMTP, the Telegram Bot API (for messages the backend sends on its own),
   Google Calendar and the policy index. They run after the database commit and never raise, so an external failure
   never undoes a change.
6. **Data** — SQLite holds the club data and the LangGraph checkpoints; ChromaDB holds the policy vectors. The
   database is the source of truth; the Google calendars are views synced from it.

`app/runtime.py` builds every part once per process and wires them together; `app/agent/deps.py` is the single
object the agent receives, so the agent depends on interfaces rather than on concrete integrations.

### 1.3 The life of a message: "Book class 12"

1. The member sends the text in Telegram. `bot.py` receives it and calls `POST /chat` with the user's Telegram ID.
2. `api.py` checks the token and calls `ChatAgent.handle()`. The user's thread (`chat-<telegram id>`) is loaded from
   the checkpointer; it has no open question, so the graph starts at `route`.
3. **route** (no LLM) checks that the member session is still valid (plan live, account still linked) and passes the
   message on.
4. **understand** sends the message to the LLM, which returns `Understanding(intent="book_class", class_id=12)`.
   Grounding keeps only values written in the message. The code checks that the member role may book, and starts
   the `book_class` flow with `class_id = "12"` as a pre-filled answer.
5. **flow_step** runs the flow one step per pass:
   * the slot's preparation checks that the plan is a punch card with credits;
   * `"12"` is validated by the same parser as a typed answer, plus every booking rule (`check_can_book`);
   * the confirmation question "Book Zumba (#12) …? It uses 1 studio credit" is asked with `interrupt()`. The graph
     pauses, its state is saved, and the question is the reply.
6. The member taps **Yes**. `handle()` sees the waiting question and resumes the graph with the answer.
7. The flow runs `tools.book_class`, which calls `BookingService.book()`: the rules are checked again, the spot and
   the credit are taken with conditional `UPDATE`s (no overselling), the booking is committed, and then the
   member's Google calendar is updated.
8. The tool returns "✅ Booked …"; the flow ends, the exchange is added to the short history, and the reply goes back
   through the API to the bot.

### 1.4 State and persistence

| What | Where | Survives a restart |
|------|-------|--------------------|
| Members, classes, bookings, requests, codes | SQLite (`db_data` volume) | yes |
| Chat threads (mode, open question, collected values, last 4 exchanges) | LangGraph checkpoints in SQLite | yes |
| Approval threads waiting for the manager | LangGraph checkpoints in SQLite | yes |
| Policy vectors (with the PDF's SHA-256) | ChromaDB (`chroma_data` volume) | yes |
| Which answer buttons are active | the bot's memory | no — the user can type the answer instead |

### 1.5 Security boundaries

* Only the bot can call the API: every endpoint except `/health` requires the `X-Internal-Token` shared secret.
* Roles are checked in code on every message: a member session must belong to a live plan linked to this Telegram
  account, and Admin mode only to the manager's Telegram ID. The model never decides permissions.
* Signing in to a plan from a new Telegram account, registering and resetting a member ID all require a one-time
  email code (hashed, 10 minutes, 5 attempts).
* Secrets (`.env`, the Google key) are passed at run time and never built into the image.

## 2. The agent — hybrid LLM + deterministic flows

One LangGraph thread per Telegram user (`chat-<telegram user id>`), checkpointed in SQLite:

1. **route** handles hat buttons (`start`, `hat_guest`, `hat_member`, `hat_admin`, `logout`, `sync_calendar`),
   checks that a member session is still valid (plan live, account still linked) and takes fast paths that need no
   LLM (help, a typed member ID).
2. **understand** asks the LLM for the intent and any values the user stated explicitly, as **structured output**:
   the Pydantic schema `Understanding` (`with_structured_output(..., method="json_schema")`, so Ollama constrains the
   reply to the schema). Choosing the intent is choosing the tool. Role permissions are enforced here in code: an
   intent outside the current mode gets guidance instead of running.
3. **flow_step** runs the chosen `Flow`: it fills each slot (LLM values are parsed and validated exactly like typed
   answers), asks for Yes / No confirmation for every change, then invokes the flow's **LangChain tool** (section 3).
   Each pass handles one step and loops back, so at most one `interrupt()` happens per pass and no side effect runs
   before it.

While a question is open the thread is interrupted; the next message resumes it. A hat button starts a new turn and
discards the open question. Typing `cancel` stops any flow.

**Changing the subject mid-flow.** Answers are handled by deterministic validators (fast, no LLM) whenever that is
safe; the LLM is consulted only where a reply could be something else. A typed reply is checked before it is used
as an answer when the question takes free text (member name, instructor, cancellation reason) or the reply has 3+
words (and is not a button label), and again whenever it fails validation. The check is two LLM steps: first a small
classifier sees the open question and the reply and decides `answer`, `club_question` or `new_request`; only a
`new_request` goes through the full intent classification. Then:

* `answer` → the reply is validated as the answer (so "Dana Levi Cohen" or "The instructor is sick" stay answers).
* `club_question` → it is answered from the policy (RAG) and the open question is asked again; nothing is lost.
* a quick request that needs no questions (status, schedule, help, pending requests) → it is answered and the open
  question is asked again, under "↩️ Back to your request".
* `new_request` allowed in the current mode → that flow starts instead (e.g. "I want to register" while asked for
  a member ID). Not allowed → the user is told why (e.g. "please sign in first") and the open question is asked again.
* the same request restated with new values → the new values replace the old ones; answers given before the first
  changed value are kept, later ones are asked again (they may depend on it, e.g. a code sent to the email). Restated
  with nothing new while a free-text question is open → the question is asked again (it is not taken as a name).

Outside Admin mode, "cancel class 25" means the member's own booking, not cancelling the class. A member ID sent on
its own signs in to that plan from any mode; the 🔑 Member button always asks which member ID, offering the plans this
Telegram account is already linked to as buttons (those need no new code).

A single token with a digit or `@` is treated as a mistyped value (ID, code, date, email) and asked again without an
LLM call. Yes/No questions also accept polite forms such as "yes please" or "no thanks".

If the model does not respond, a new free-text message gets "the language model is not responding, please try again"
(instead of a misleading "I did not catch a request"), while answers inside an open flow are still validated and
the buttons keep working.

## 3. Tools (`app/agent/tools.py`)

The club's business capabilities are **LangChain tools** (`@tool`), each with a Pydantic argument schema and a
description. The LLM picks the tool (the intent in its structured output); the flow engine fills and validates the
arguments, asks for confirmation before any change, and calls `tool.invoke(args, config)`. The database session and
the agent's dependencies are passed in the `RunnableConfig`, so they never appear in a tool's schema.

| Tool | What it does | External API |
|------|--------------|--------------|
| `search_club_policy` | answers a club question through the RAG chain | Ollama |
| `get_class_schedule` | studio classes of the next 14 days (with bookings for the manager) | – |
| `get_member_status` | plan, validity, credits, freeze, pending request, bookings | – |
| `book_class` | books a class with a punch-card credit | Google Calendar |
| `cancel_booking` | cancels a booking (refund 24+ h before) | Google Calendar |
| `submit_freeze_request` | sends a freeze request for approval | Telegram Bot API |
| `submit_unfreeze_request` | asks to end an approved freeze early | Telegram Bot API |
| `withdraw_request` | withdraws the pending request and updates the manager's card | Telegram Bot API |
| `cancel_plan` | cancels the plan, its bookings and personal calendar | Google Calendar, SMTP |
| `add_class` | adds a class to the schedule and club calendar | Google Calendar |
| `update_class` | changes a class and notifies its booked members | Google Calendar, Telegram, SMTP |
| `cancel_class` | cancels a class, refunds and notifies its members | Google Calendar, Telegram, SMTP |
| `get_class_roster` | who is booked for a class | – |
| `show_pending_requests` | sends the manager every pending request card again | Telegram Bot API |
| `decide_request` | approves / declines a request and notifies the member | Telegram, SMTP, Google Calendar |
| `sync_google_calendar` | makes the Google calendars match the database for a month | Google Calendar API |

Not tools: help, and the account-access flows (register, sign in, recover member ID). They create the chat session
itself and must run through their email-verification steps.

## 4. RAG pipeline (`app/integrations/rag.py`, `app/agent/understanding.py`)

Policy answers are **quotes**: the model chooses which policy sentences answer the question, and the reply is those
sentences word for word. The model never writes the answer, so it cannot change a number or mix two rules.

1. **Source:** `data/country_park_club_policy.pdf`, generated from `app/policy.py` (the rules the code enforces).
   Every sentence is written to stand on its own when quoted: no "see section 5", and no "it" or "the decision"
   that depends on the sentence before.
2. **Extraction (structure- and table-aware, `pdfplumber`):** tables are found on each page and kept apart from the
   text. Each table row becomes one line that names its columns
   (`Class: Zumba · Days & Time: Fri, 10:00 · Duration: 60 min · Room: Studio Room A · Capacity: Max 20`), headings
   are recognized by their font, the page footer is dropped, and body text is split into whole sentences.
3. **Chunking:** a chunk is a heading line plus whole sentences of that section, one per line, up to 700 characters.
   No sentence is ever cut, so any line can be quoted.
4. **Embeddings and storage:** `nomic-embed-text` (Ollama) vectors in a ChromaDB collection. The PDF's SHA-256 is
   stored with the collection; the backend re-indexes only when the file changed (checked at start-up).
5. **Retrieval (hybrid):** every chunk is ranked by embedding similarity, and that ranking is fused with a keyword
   ranking (reciprocal rank fusion), so a passage naming the asked term ("swim cap", "towel") is found even when
   its embedding ranks it low. The top 4 chunks are used.
6. **Answer (LCEL chain):**
   ```python
   RunnablePassthrough.assign(numbered=retrieve_and_number_sentences, history=last_turns)
   | RunnableBranch((nothing_retrieved, "I could not find that in the club policy..."),
                    RunnablePassthrough.assign(quote=ChatPromptTemplate | ChatOllama.with_structured_output(PolicyQuote))
                    | quote_reply)
   ```
   The model sees the numbered sentences under their headings and returns a `PolicyQuote` (Pydantic structured
   output): the numbers of the fewest sentences that answer, at most 4. `quote_reply` prints those sentences in
   policy order under "📄 From the club policy:", ignores numbers that were not offered, and answers "I could not
   find that in the club policy. The front desk will be happy to help." when none was chosen.

## 5. Human-in-the-loop approvals

Each freeze / unfreeze request runs in its own thread (`approval-<request id>`):
`notify_manager` → `wait_for_decision` (`interrupt`) → end.

* The manager receives a card immediately (member name, plan, dates, attached photo/document) with Approve / Decline.
* The decision resumes the thread (from the card or from the Admin chat), applies the rules, notifies the member by
  email and Telegram and edits the card with the final status.
* Requests closed without a decision (withdrawn by the member, expired, or plan cancelled/expired) are finished by
  `close_resolved()`, which also edits the card.

## 6. External integrations

| Service | How | Used for |
|---------|-----|----------|
| **Telegram** | python-telegram-bot (the bot container) and the Bot API from the backend (`app/integrations/telegram.py`) | the chat itself; request cards with Approve / Decline for the manager; notices to members |
| **Google Calendar** | Google Calendar API with a service account (`app/integrations/google_calendar.py`) | the club calendar with every active class; a personal calendar per member with their upcoming bookings, shared read-only with their email |
| **SMTP email** | `smtplib` (`app/integrations/email.py`) | verification codes, request decisions, class changes and cancellations, plan cancellation |
| **Ollama** | `langchain-ollama` (`ChatOllama`, `OllamaEmbeddings`) | intent understanding, policy answers, embeddings |
| **ChromaDB** | HTTP client | the policy vector store |

Calendars: event IDs are deterministic, so syncing is idempotent. The maintenance thread syncs the current month once
per month and purges past events from personal calendars daily; the manager can sync any month on demand. When a
month is first needed (its schedule is shown, or the manager adds a class in it), its recurring timetable is created
and appears on the club calendar. Bookings are made only through the bot.

## 7. Domain rules (enforced in `app/services`, defined in `app/policy.py`)

* **Plans:** exactly three — Monthly (30 days, $110), Annual (365 days, $1,080), 10-Class Studio Punch Card
  (180 days, $150, 10 credits). Statuses: `active`, `frozen`, `expired`, `cancelled`. Expired and cancelled plans
  cannot sign in. Validity is inclusive (`valid_until = opened + days − 1`).
* **Minimum ages:** gym 14, group studio classes 16, sauna 18; the pools have no minimum age. Ages are checked at the
  front desk, so they appear in the policy (and its answers) but are not stored by the bot.
* **Registration:** email verified by a one-time code (10 minutes, 5 attempts, 60 s resend cooldown, hashed, consumed
  once); unique member name per email among live plans; health declaration.
* **Telegram sign-in:** each Telegram account links to a member ID once through an email code; several accounts may
  share one ID. A member ID reset signs out every other linked account.
* **Classes:** only the six classes of the official timetable, each with a fixed duration; they must fit the opening
  hours and may not overlap in the same room (also when the month is seeded). Capacity 1–50, never below bookings.
  A class is added or moved only to a future time; a class that has started can no longer be changed or cancelled.
* **Bookings:** punch card only, within the 14-day window, not started, not on frozen dates, not after expiry, one per
  class, atomic (conditional UPDATEs and a partial unique index prevent overselling and double booking).
  Cancelling ≥ 24 h before the class refunds the credit.
* **Freeze:** explicit dates, 1–90 days, not in the past, starting on or before expiry; one pending request per
  member; a new freeze only after the previous one ended; pending freezes expire once their start date has passed,
  pending unfreezes once the freeze has ended, and any pending request closes when the plan expires or is cancelled.
  Approval extends validity and releases bookings inside the window with refunds. Moving a class into a member's
  freeze (or past their expiry) releases that booking with a refund.
* **Unfreeze:** for an approved freeze (started or not), manager approval required; unused days are removed from the
  validity and bookings after the new expiry are released with refunds.
* **Cancel plan:** releases future bookings, deletes the personal calendar, closes pending requests, unlinks Telegram
  accounts and emails a confirmation.

## 8. Maintenance (every `MAINTENANCE_INTERVAL_MINUTES`, retried after 60 s on failure)

Index the policy PDF once per start-up (until it succeeds) · refresh plan statuses · expire stale requests and update
their cards · seed the booking window · monthly calendar sync · daily purge of past personal events.

## 9. API (internal, for the bot only)

| Method | Path | Body | Notes |
|--------|------|------|-------|
| `POST` | `/chat` | `telegram_user_id`, `text`, `event?`, `attachment?` | returns `text`, `buttons`, `role`, `member_id` |
| `POST` | `/requests/{request_id}/decision` | `telegram_user_id`, `approved` | 403 unless the caller is the manager |
| `GET` | `/health` | – | no token needed |

Every call except `/health` requires the `X-Internal-Token` header.

## 10. Environment variables

See [`.env.example`](.env.example). Key settings: `TELEGRAM_BOT_TOKEN`, `ADMIN_TELEGRAM_ID`, `INTERNAL_API_TOKEN`,
`DEV_MODE`, `DATABASE_URL`, `LANGGRAPH_DB_PATH`, `OLLAMA_*`, `CHROMA_*`, `POLICY_PDF_PATH`, `SMTP_*`,
`ENABLE_GOOGLE_CALENDAR`, `GOOGLE_SERVICE_ACCOUNT_FILE`, `CLUB_SCHEDULE_CALENDAR_ID`, `GOOGLE_CALENDAR_TIMEZONE`,
`MAINTENANCE_INTERVAL_MINUTES`.

## 11. Challenges and decisions

**Hybrid agent instead of a free tool-calling loop.** The LLM decides *what* the user wants (the tool, as Pydantic
structured output); deterministic code decides *whether and how* it happens: validation, role permissions, a Yes / No
confirmation before every change, then the tool call. A local 7B model calling tools on its own would sometimes skip
a check or act on a guessed value; here a wrong guess can at most ask the wrong question.

**Grounding the model's values.** A small model sometimes copies values from earlier messages or invents them (a date
for "book class 25"). Every extracted value must appear in the current message (`app/agent/grounding.py`), and
clear-cut values (class numbers, emails, IDs, rooms, written dates) are read with patterns, which is more reliable.

**Changing the subject in the middle of a question.** Users often answer a question with a different request or a
club question. A two-step check (a small "answer / club question / new request" classifier, then the full intent
classification) runs only where a reply could be something else, so ordinary answers stay fast and never reach the
LLM.

**Retrieval misses.** Embeddings alone ranked the dress-code passage low for "Do I need a swim cap?". Fusing a keyword
ranking with the embedding ranking (reciprocal rank fusion) fixed this class of misses for any question that names a
term written in the policy.

**Rules in one place.** `app/policy.py` holds every rule; the PDF is generated from it. The assistant quotes the same
numbers the code enforces, so they cannot drift apart.

**Human approval that survives restarts.** Each freeze request waits in its own LangGraph thread (`interrupt`)
checkpointed in SQLite, so a pending approval survives backend restarts and can be decided from a Telegram card or
from the chat.

**CPU-only local model.** `qwen2.5:7b` on a CPU answers in a few seconds. The model is loaded before the backend
reports healthy, prompts keep their fixed part first so Ollama reuses its prompt cache, and the history sent to the
model is short.

**Consistency over the calendars.** The database is the source of truth; Google calendars are views synced from it
with deterministic event IDs, so a sync can always be repeated safely.

**Known limits.** The answer quality depends on a 7B model: for questions the policy does not cover directly, it can
still over-generalize a nearby rule. The deployment is not production-hardened (see the README).
