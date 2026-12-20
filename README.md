# Nira - RAG Based AI Assistant

Nira is a local, production-style AI chat assistant with a ChatGPT/Claude-like interface.
It has two modes:

- **General AI**: normal conversation with Markdown and syntax-highlighted code.
- **Document AI**: answers questions from your uploaded PDFs (Retrieval-Augmented Generation) and cites document names and page numbers. Questions outside the PDFs are answered from general knowledge.

It runs on Windows (and any OS with Python 3.11+) with Flask, SQLite, FAISS, Sentence Transformers, and any OpenAI-compatible chat API.

---

## Features

### Interface
- Sidebar with Nira logo, **New Chat**, search box, conversation history, uploaded documents, Settings, profile and logout.
- Welcome screen ("How can I help you today?"), multiline composer, send button, attachment button.
- Enter sends; Shift+Enter adds a new line. The chat auto-scrolls.
- Attached files show name and a remove button before sending.
- Loading/typing indicator, stop generation, regenerate answer.
- Copy answer, copy code blocks, edit a previous user message and ask again.
- Thumbs up / thumbs down feedback on answers.
- Rename and delete conversations, clear a conversation, export as TXT or Markdown.
- Light, dark and system themes.
- Desktop sidebar; collapsible sidebar on mobile.

### PDF and RAG
- Upload one or many PDFs. Drag and drop works in the sidebar and the composer.
- Upload status for each file: Uploading, Processing, Generating embeddings, Completed, Failed.
- A failed PDF shows a Retry button. It runs processing again on the stored file with the current server settings, for example after raising `OCR_DPI` or turning OCR on. No new upload is needed.
- Text is extracted page by page, split into overlapping chunks, embedded with a local Sentence Transformers model (or an OpenAI-compatible embeddings API for low-memory hosts), and stored in a per-user FAISS index.
- Scanned PDFs with no text layer are read with local OCR (RapidOCR + pypdfium2). Pages with fewer than `OCR_MIN_TEXT_CHARS` characters of embedded text are rendered to images and recognized page by page. OCR runs on the CPU with no external service or API key.
- Chunks and embeddings are also saved in SQLite so a deleted or damaged index can be rebuilt.
- Hybrid search combines vector similarity with exact keyword matching, so names, model numbers, and other exact terms match better.
- Document AI lists the source document names and page numbers for facts from your PDFs.
- When the answer is not in the documents, Nira answers from general knowledge, says the PDFs do not cover it, and does not invent citations.
- Nira answers general and consensual adult questions directly. The AI provider can still decline requests under its own safety policy.
- Broad requests (summary, key points, MCQs, interview questions, study notes, compare) use chunks sampled across all of your PDFs.
- Conversation history is used for follow-up questions.
- Documents and indexes are isolated per user.

### Security and reliability
- Combined sign-in and sign-up page. Every page and API needs a signed-in account.
- Passwords hashed with Werkzeug (PBKDF2). Sessions handled by Flask-Login.
- CSRF token required for all state-changing requests (`X-CSRF-Token` header or hidden form field).
- Rate limiting with Flask-Limiter.
- Upload validation: extension, MIME type, `%PDF-` magic bytes, size limit, page limit, encryption check.
- Row-level ownership checks on every conversation, message and document request.
- Strict Content Security Policy and other security headers.
- API keys stay in `.env` on the server and are never sent to the browser.
- Clear error messages and retry of failed LLM calls. Stream errors are saved in the conversation and can be retried with Regenerate.
- Interrupted work is recovered at startup (stuck messages become "stopped", stuck documents become "failed").

---

## Architecture

```
Browser (HTML5, CSS3, vanilla JS, Bootstrap 5, marked, DOMPurify, highlight.js)
   |
   |  fetch / SSE (text/event-stream over POST)
   v
Flask app (app.py)
   |- auth.py          register, login, logout, CSRF, rate limits
   |- chat.py          pages, conversation API, document API, /api/chat/stream
   |- conversation.py  titles, history, export, ownership
   |- rag_engine.py    prompts, LLM client, retrieval, document context
   |- pdf_processor.py PDF text extraction, OCR fallback for scanned pages, chunking, background processing
   |- embeddings.py    Sentence Transformers + per-user FAISS vector store
   |- database.py      SQLAlchemy models (User, Conversation, Message, Document, DocumentChunk)
   v
SQLite (instance/database.db)   uploads/   vector_store/user_<id>/index.faiss + index.meta.json
```

### Request flow
1. The user sends a message. The browser calls `POST /api/chat/stream` with `fetch` and reads the response stream.
2. The server saves the user message, checks the LLM configuration, and starts an SSE stream: `start`, `sources` (document mode), `token`..., then `done` or `error`.
3. In Document mode the server builds a search query (short questions are rewritten with recent history), searches the user's FAISS index, filters by score threshold, and builds a numbered context with `[Source: file, page N]` labels. If no document context is found (no documents, or nothing relevant), it sends the question to the LLM with an empty context and no document citations.
4. The LLM answer streams back token by token. The final text is saved to SQLite.
5. If the user presses Stop, the client aborts the request; the server saves the partial answer with status `stopped`.

### Streaming endpoint events
| Event | Data |
| --- | --- |
| `start` | `{conversation, user_message, assistant_message, mode}` |
| `sources` | `{sources: [{index, document_id, document_name, page, url}]}` (Document mode; empty in General mode) |
| `token` | `{content}` |
| `done` | `{assistant_message, conversation}` |
| `error` | `{error, assistant_message, conversation}` |

### Database tables
- `users`: id, username, full_name (optional), email, password_hash, timestamps.
- `conversations`: id, user_id, title, mode, timestamps.
- `messages`: id, conversation_id, role (`user`/`assistant`), content, status (`completed`/`stopped`/`error`), sources JSON, timestamps.
- `documents`: id, user_id, original_name, stored_name, size, pages, status, error, progress, chunk_count, timestamps.
- `document_chunks`: id, document_id, user_id, page_number, chunk_index, content, embedding (BLOB), timestamps.

---

## Folder structure

```
rag_ai_assistant/
|-- app.py                     Flask app factory, security headers, error handlers, CLI
|-- config.py                  Environment configuration
|-- requirements.txt
|-- .env.example               Environment template
|-- .gitignore
|-- README.md
|-- backend/
|   |-- database.py            SQLAlchemy models and helpers
|   |-- auth.py                Authentication, CSRF, rate limiter
|   |-- conversation.py        Conversation queries and export
|   |-- embeddings.py          Embedding service and FAISS vector store
|   |-- pdf_processor.py       PDF extraction, OCR fallback, chunking, processing pipeline
|   |-- rag_engine.py          Prompts, LLM, retrieval, SSE token streaming
|   |-- chat.py                Chat page, APIs and SSE stream
|-- templates/
|   |-- base.html  login.html  dashboard.html  chat.html  error.html
|-- static/
|   |-- favicon.svg
|   |-- css/style.css
|   |-- js/theme.js  upload.js  chat.js
|-- instance/                  SQLite database (created at runtime)
|-- uploads/                   Uploaded PDFs (per user)
|-- vector_store/              Per-user FAISS indexes
|-- tests/
    |-- conftest.py  pdf_fixture.py  fake_llm.py
    |-- test_app.py  test_rag.py  test_ocr.py  test_chat_stream.py
    |-- test_fake_llm.py  test_live_llm.py
```

---

## Requirements

- Windows 10/11 (also works on macOS/Linux)
- Python 3.11 or newer (tested with Python 3.14)
- Internet access on first run (to download the embedding model and CDN assets)
- An API key for OpenAI or any OpenAI-compatible Chat Completions provider

Front-end libraries (Bootstrap 5.3.3, Bootstrap Icons 1.11.3, marked 12.0.2, DOMPurify 3.1.6, highlight.js 11.9.0) load from jsDelivr CDN.

---

## Setup on Windows (PowerShell or Git Bash)

```bash
cd "D:/RAG Based AI Assistant/rag_ai_assistant"

# 1. Create a virtual environment
python -m venv .venv

# 2. Install dependencies
.venv/Scripts/python.exe -m pip install --upgrade pip
.venv/Scripts/python.exe -m pip install -r requirements.txt
```

If you use `uv` (faster):

```bash
uv venv .venv
uv pip install --python .venv/Scripts/python.exe -r requirements.txt
```

### Configure `.env`

A local `.env` already exists with a generated `SECRET_KEY`. Open it and set your LLM values:

```ini
LLM_API_KEY=your-real-key
LLM_BASE_URL=https://api.openai.com/v1
LLM_MODEL=gpt-4o-mini
```

If `.env` is missing, copy `.env.example` to `.env` and set a long random `SECRET_KEY`.

Examples for other OpenAI-compatible providers:

| Provider | `LLM_BASE_URL` | `LLM_MODEL` example |
| --- | --- | --- |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` |
| Groq | `https://api.groq.com/openai/v1` | `llama-3.3-70b-versatile` |
| OpenRouter | `https://openrouter.ai/api/v1` | `openai/gpt-4o-mini` |
| Together | `https://api.together.xyz/v1` | `meta-llama/Llama-3.3-70B-Instruct-Turbo` |
| Ollama (local) | `http://127.0.0.1:11434/v1` | `llama3.1` (any non-empty key) |

The provider must support `POST /chat/completions` with `stream=true` (OpenAI-style SSE).

### Run the app

```bash
.venv/Scripts/python.exe app.py
```

Open http://127.0.0.1:5000, create an account, and start chatting.

The first document upload downloads the embedding model (`~90 MB`) and loads it, which takes about 30 seconds. Later uploads are much faster.

---

## Deploy on Railway (free)

The repo includes `Dockerfile`, `requirements-cloud.txt`, and `.dockerignore`. The Docker image skips Torch and local OCR, so it fits a small free instance. It uses Gemini (or another OpenAI-compatible API) for both chat and embeddings.

1. In Railway, create a project from this GitHub repo. Railway detects `Dockerfile`.
2. Add a volume and mount it at `/data`.
3. Add these service variables:

   ```ini
   DATA_DIR=/data
   SECRET_KEY=<long-random-string>
   SESSION_COOKIE_SECURE=1
   TRUST_PROXY=1
   LLM_API_KEY=<your-gemini-key>
   LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai
   LLM_MODEL=gemini-3.5-flash-lite
   EMBEDDING_PROVIDER=openai
   EMBEDDING_MODEL=gemini-embedding-001
   EMBEDDING_DIMENSIONS=768
   OCR_ENABLED=0
   ```

4. Generate a public domain for the service and open it.

The Railway Free plan needs no card. It gives a 0.5 GB volume, 0.5 GB RAM, and $5 of monthly usage credit. Services sleep after 5-10 minutes idle and wake on the next request. OCR is off in this image, so scanned image PDFs without a text layer are not readable there. Text PDFs work normally.

## Deploy on Render

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/pakanatimahesh525-pixel/rag-based-ai-assistant)

The repo includes `render.yaml`. It creates a paid Python web service (`1c-2g`) with a 5 GB persistent disk mounted at `/var/data`. Render requires a payment method for paid services and disks.

1. Open the deploy link above and sign in to Render.
2. Connect the GitHub repo and apply the Blueprint.
3. Enter `LLM_API_KEY` when Render asks for it. Render generates `SECRET_KEY` for you.
4. When the deploy finishes, open the `.onrender.com` URL and create your account.

`DATA_DIR=/var/data` keeps the SQLite database, uploaded PDFs, FAISS indexes, and the embedding model on the disk across deploys. The start command uses one Gunicorn worker with 8 threads so background PDF processing, SQLite, and the in-process rate limiter stay in one process. Vercel is not suitable for this app because it has no persistent disk, no long-lived background threads, and limits local ML packages and uploads.

---

## Environment variables

| Name | Default | Purpose |
| --- | --- | --- |
| `SECRET_KEY` | random | Flask session and CSRF signing key. Set a fixed long random value. |
| `FLASK_DEBUG` | `0` | Debug mode (`1`/`0`). Keep `0` for normal use. |
| `HOST` / `PORT` | `127.0.0.1` / `5000` | Bind address and port. |
| `LLM_API_KEY` | empty | Provider API key. Aliases: `OPENAI_API_KEY`. |
| `LLM_BASE_URL` | `https://api.openai.com/v1` | OpenAI-compatible API base URL. Alias: `OPENAI_BASE_URL`. |
| `LLM_MODEL` | `gpt-4o-mini` | Model name. Alias: `OPENAI_MODEL`. |
| `LLM_TEMPERATURE` | `0.3` | Sampling temperature. |
| `LLM_TIMEOUT_SECONDS` | `90` | Request timeout. |
| `LLM_MAX_RETRIES` | `1` | Retries for transient LLM errors. |
| `LLM_MAX_TOKENS` | `2048` | Max answer length. |
| `EMBEDDING_PROVIDER` | `local` | `local` for Sentence Transformers, or `openai` for an OpenAI-compatible embeddings API. |
| `EMBEDDING_MODEL` | `sentence-transformers/all-MiniLM-L6-v2` | Local model, or API model such as `gemini-embedding-001` when `EMBEDDING_PROVIDER=openai`. |
| `EMBEDDING_DEVICE` | `cpu` | `cpu` or `cuda` (local mode). |
| `EMBEDDING_BATCH_SIZE` | `32` | Embedding batch size. |
| `EMBEDDING_API_KEY` | `LLM_API_KEY` | API key for API embeddings. |
| `EMBEDDING_BASE_URL` | `LLM_BASE_URL` | Base URL for API embeddings. |
| `EMBEDDING_DIMENSIONS` | `0` | Output dimensions for API embeddings; `0` uses the provider default. |
| `EMBEDDING_TIMEOUT_SECONDS` | `60` | Timeout for each API embedding request. |
| `CHUNK_SIZE` / `CHUNK_OVERLAP` | `1000` / `150` | Text chunking (characters). |
| `RAG_TOP_K` | `6` | Chunks sent to the LLM. |
| `RAG_CANDIDATE_K` | `14` | Candidate chunks before filtering. |
| `RAG_SCORE_THRESHOLD` | `0.28` | Minimum cosine similarity to accept a chunk. |
| `RAG_MAX_CONTEXT_CHARS` | `14000` | Maximum context size. |
| `MAX_HISTORY_MESSAGES` | `12` | Recent messages used for follow-up questions. |
| `MAX_UPLOAD_MB` | `20` | Maximum size of one PDF. |
| `MAX_REQUEST_MB` | `60` | Maximum size of one request (several PDFs). |
| `MAX_PDF_PAGES` | `500` | Maximum pages in one PDF. |
| `OCR_ENABLED` | `1` | Read scanned pages with OCR when they have almost no text. |
| `OCR_MIN_TEXT_CHARS` | `25` | Pages with fewer text characters than this are treated as scanned and sent to OCR. |
| `OCR_DPI` | `200` | Render resolution for OCR. Higher is more accurate but slower. |
| `OCR_MAX_PAGES` | `100` | Maximum number of scanned pages OCR will process in one PDF. |
| `DATABASE_URL` | `sqlite:///instance/database.db` | Optional SQLAlchemy URL. |
| `RATELIMIT_ENABLED` | `1` | Enable or disable rate limits. |
| `RATELIMIT_STORAGE_URI` | `memory://` | Rate limit storage. |
| `SESSION_COOKIE_SECURE` | `0` | Set to `1` when serving over HTTPS. |
| `DATA_DIR` | project folder | Folder for `instance/`, `uploads/`, and `vector_store/`. Set to a mounted disk path in production. |
| `TRUST_PROXY` | `0` | Set to `1` behind one reverse proxy (for example Render) so HTTPS and client IPs are detected. |

---

## Testing

Run the test suite (uses a temporary database and folders, real embedding model, a stubbed LLM stream):

```bash
cd "D:/RAG Based AI Assistant/rag_ai_assistant"
.venv/Scripts/python.exe -m pytest -q
```

Result at the time of writing: 38 passed, 1 skipped. The skipped test is the live LLM test. The OCR tests skip themselves when the OCR packages are not installed.

What the tests cover:
- Registration, login, logout, duplicate users, open-redirect blocking, CSRF, session reset on sign-in, rate-limited routes.
- PDF validation, text extraction, chunking, failed PDF status.
- OCR: image-only PDFs with no text layer are read, indexed, and cited; the OCR page limit, the OCR off switch, and blank scans are handled.
- Retry: a failed scan is indexed after OCR is enabled and the Retry endpoint is called; retry rejects completed, busy, missing, and other users' documents.
- Real embeddings and FAISS persistence, semantic retrieval, broad summaries, follow-ups, multi-PDF compare.
- Cross-user isolation of documents, chunks and conversations.
- Document streaming with sources, no-context refusal, no-documents guard.
- General streaming with Markdown, regenerate, edit, delete, clear, rename, mode switch, search, export, feedback.
- Real LLM client against a local fake OpenAI-compatible server (`tests/fake_llm.py`, no API key needed): SSE event order and payloads, token streaming, history in follow-up requests, Stop saving the partial answer, 401 / 429 / 500 errors, a broken stream mid-answer, and recovery on the next turn or Regenerate.
- Stream error persistence and recovery (with a stubbed token generator).
- Persistence across a new app instance.

Live LLM smoke test (needs a real key in `.env` or the environment):

```bash
# Git Bash
RUN_LIVE_LLM_TESTS=1 .venv/Scripts/python.exe -m pytest tests/test_live_llm.py -q
```

```powershell
# PowerShell
$env:RUN_LIVE_LLM_TESTS="1"; .venv/Scripts/python.exe -m pytest tests/test_live_llm.py -q
```

### Maintenance commands

```bash
# Rebuild all FAISS indexes from SQLite chunks
.venv/Scripts/python.exe -m flask --app app reindex

# Create tables if missing
.venv/Scripts/python.exe -m flask --app app init-db
```

---

## Troubleshooting

- **"LLM is not configured" (HTTP 503)**: set `LLM_API_KEY` in `.env` and restart the app.
- **The answer says the PDFs do not cover the question**: the similarity score did not reach `RAG_SCORE_THRESHOLD`, so Nira answered from general knowledge. Lower it (for example `0.22`) for more document matches.
- **First upload is slow**: the embedding model is being downloaded. Check your internet connection and disk space.
- **A scanned PDF is slow to process**: pages with no text layer go through OCR on the CPU (about 2-5 seconds per page). Progress stays on "Processing" while OCR runs. A PDF with more scanned pages than `OCR_MAX_PAGES` fails with a clear message; split the file or raise the limit, then press Retry on the failed document.
- **OCR text is poor**: raise `OCR_DPI` (for example `300`) and press Retry on the failed document in the sidebar. Low-resolution or blurry scans may still fail; the document then shows Failed with a message.
- **Tables**: table text is extracted and indexed as plain text; table structure is not preserved.
- **`PORT` already in use**: change `PORT` in `.env`.
- **Styles or icons look broken**: the CDN (jsDelivr) is blocked or offline. Check the browser console.
- **Rate limit errors (429)**: wait a moment, or adjust limits in `backend/auth.py` / `backend/chat.py`.

---

## Known limitations

- OCR reads printed text in English and several other Latin-script languages, plus Chinese. Handwriting and very low quality scans are not reliable.
- OCR text has no layout: columns and tables become plain lines of text.
- Table layout is flattened to text.
- The in-memory rate limiter is per process; use a shared backend (for example Redis) for multiple workers.
- One local process is assumed for document processing threads.
- `pypdf` cannot recover text from every malformed PDF; such files are marked Failed with a message.
- For public deployment, use HTTPS, `SESSION_COOKIE_SECURE=1`, one Gunicorn worker with threads (as in `render.yaml`), and a shared rate limit store if you run more than one instance.
