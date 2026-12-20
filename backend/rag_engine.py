"""LangChain-based RAG engine: retrieval, prompts, and streaming LLM calls."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from urllib.parse import quote, urlparse

from flask import current_app
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from sqlalchemy import case, or_
from sqlalchemy.orm import joinedload

from backend.database import Document, DocumentChunk, Message, db
from backend.embeddings import get_embedding_service, get_vector_store

logger = logging.getLogger(__name__)


class LLMNotConfiguredError(Exception):
    """Raised when the server has no LLM API key."""


GENERAL_SYSTEM_PROMPT = """You are Nira, a thoughtful, accurate AI assistant.
Help the user with explanations, coding, writing, brainstorming, analysis, and everyday questions.
Use clear Markdown: short paragraphs, headings when useful, lists, tables, and blockquotes.
Put every code sample in a fenced code block and add the language name after the opening fence.
When you are not sure about a fact, say so plainly. Do not invent sources or claim to have browsed the web.
Keep answers focused on what the user asked. Make the answer easy to scan.
You may discuss or write consensual adult sexual content when the user asks. Be direct and non-judgmental. Do not produce illegal content, non-consensual content, or sexual content involving minors."""

DOCUMENT_SYSTEM_PROMPT = """You are Nira, an AI assistant in Document mode. You answer questions about the user's uploaded PDF documents, and you can also answer general questions when the documents do not cover them.

RULES FOR DOCUMENT MODE:
1. Use the document context supplied below when it is relevant to the question. Cite each fact that comes from the documents with its bracketed number, for example [1] or [2][3]. Use only the numbers that appear in the context.
2. If the documents do not cover the question, or the question is about another topic, answer it from your general knowledge. Say clearly that this part is not from the uploaded documents. Do not invent document citations.
3. If you are unsure about a fact, say so plainly instead of guessing.
4. If documents disagree, point out the difference and cite both.
5. For summaries, cover the main ideas of all documents in the context. For MCQs or interview questions, base every question and answer on the context and cite the source page in the answer key.
6. For comparisons, organize the answer by document or by criterion and cite each document.
7. You may use earlier conversation turns to understand what the user refers to. Facts from documents still need citations from the context below.
8. If the user asks for a simple explanation, use plain language. If the user asks for detail, be thorough.
9. Use Markdown formatting and fenced code blocks where helpful.
10. You may discuss or write consensual adult sexual content when the user asks. Be direct and non-judgmental. Do not produce illegal content, non-consensual content, or sexual content involving minors.

DOCUMENT CONTEXT (each block starts with its citation number, file name, and page number):
{context}
"""

# Queries that need broad coverage of the documents rather than a few similar chunks.
_BROAD_PATTERNS = [
    re.compile(r"\b(?:summar(?:ize|ise|y)|overview|tl;?dr)\b.{0,45}\b(?:all|my|the|this|these|uploaded|entire|whole)?\s*(?:documents?|pdfs?|docs?|files?|papers?|books?|sources?)\b", re.I),
    re.compile(r"^\s*(?:summar(?:ize|ise|y)|overview|tl;?dr)\b", re.I),
    re.compile(r"\b(?:main|central|primary|overall|core|key)\s+(?:topic|theme|subject|focus|purpose)\b", re.I),
    re.compile(
        r"^\s*what(?:'s| is| are)?\s+(?:(?:this|the|my|the uploaded|this uploaded|these|those)\s+)?"
        r"(?:paper|document|pdf|file|article|study|report|book|sources?)s?\s+about\b",
        re.I,
    ),
    re.compile(r"\b(?:chapter[- ]wise|chapter[- ]by[- ]chapter|all chapters|every chapter)\b", re.I),
    re.compile(r"\b(?:key|main)\s+(?:points|takeaways|ideas|findings)\b", re.I),
    re.compile(r"\b(?:study|revision)\s+notes?\b", re.I),
    re.compile(r"\b(?:mcqs?|multiple[- ]choice|quiz|interview questions?|exam questions?|practice questions?)\b", re.I),
    re.compile(r"\b(?:generate|create|make|give|write)\b.{0,30}\bquestions?\b", re.I),
    re.compile(r"\b(?:compare|comparison|versus|vs\.?)\b|\bdifferences?\s+between\b", re.I),
    re.compile(r"\bquestions?\s+and\s+answers?\b", re.I),
]

# Phrases that point back to an earlier turn. Generic question words such as
# "how", "why" or "and" are left out: they appear in most new questions too.
_FOLLOW_UP_PHRASE_RE = re.compile(
    r"\b(?:what about|how about|elaborate|explain (?:further|more)|continue|"
    r"tell me more|more about|the same|previous|earlier|above)\b",
    re.I,
)
# Pronouns only count as a reference in short questions, where they almost
# always point at the previous turn.
_REFERENCE_RE = re.compile(r"\b(?:it|its|they|them|their|this|that|these|those)\b", re.I)


def llm_configured() -> bool:
    cfg = current_app.config
    return bool((cfg.get("LLM_API_KEY") or "").strip() and (cfg.get("LLM_MODEL") or "").strip())


def llm_status() -> dict:
    cfg = current_app.config
    configured = llm_configured()
    provider = ""
    if configured:
        try:
            provider = urlparse(cfg.get("LLM_BASE_URL") or "").netloc
        except Exception:
            provider = ""
    return {
        "configured": configured,
        "model": cfg.get("LLM_MODEL", "") if configured else "",
        "provider": provider,
    }


def get_llm() -> ChatOpenAI:
    if not llm_configured():
        raise LLMNotConfiguredError("The AI service is not configured on the server.")
    cfg = current_app.config
    return ChatOpenAI(
        model=cfg["LLM_MODEL"],
        api_key=cfg["LLM_API_KEY"],
        base_url=cfg["LLM_BASE_URL"],
        temperature=float(cfg.get("LLM_TEMPERATURE", 0.3)),
        timeout=float(cfg.get("LLM_TIMEOUT_SECONDS", 90.0)),
        max_retries=int(cfg.get("LLM_MAX_RETRIES", 1)),
        streaming=True,
        use_responses_api=False,
        max_tokens=int(cfg.get("LLM_MAX_TOKENS", 2048)),
    )


def _content_to_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                text = block.get("text")
                if text is None and block.get("type") in {"text", "text_delta", "output_text"}:
                    text = block.get("content")
                if isinstance(text, str):
                    parts.append(text)
            else:
                text = getattr(block, "text", None)
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return str(content)


def stream_llm_tokens(messages):
    """Yield text chunks from the configured OpenAI-compatible chat model."""
    llm = get_llm()
    for chunk in llm.stream(messages):
        text = _content_to_text(getattr(chunk, "content", ""))
        if text:
            yield text


def friendly_llm_error(exc: Exception) -> str:
    """Turn a provider/network exception into an actionable message without secrets."""
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    if "authentication" in name or "permissiondenied" in name or "invalid api key" in text or "incorrect api key" in text:
        return "The AI service rejected the API key. Check LLM_API_KEY in the server configuration."
    if "ratelimit" in name or "rate limit" in text or "too many requests" in text or "429" in text:
        return "The AI service rate limit was reached. Wait a moment and try again."
    if "timeout" in name or "timed out" in text:
        return "The AI service took too long to respond. Try again or increase LLM_TIMEOUT_SECONDS."
    if "notfound" in name or "model_not_found" in text or "does not exist" in text:
        return "The configured LLM model was not found. Check LLM_MODEL and LLM_BASE_URL."
    if "connection" in name or "connect" in text or "apiconnection" in name:
        return "Could not reach the AI service. Check the internet connection and LLM_BASE_URL."
    return "The AI service could not complete this response. Check the LLM settings and the server log."


def _append_history_message(messages: list, role: str, content: str) -> None:
    if role == "user":
        new_message = HumanMessage(content=content)
    else:
        new_message = AIMessage(content=content)
    if messages and type(messages[-1]) is type(new_message):
        messages[-1] = type(new_message)(content=messages[-1].content + "\n\n" + content)
    else:
        messages.append(new_message)


def build_prompt_messages(mode: str, user_text: str, history: list, context: str = "") -> list:
    """Build a LangChain message list with system prompt, history, and user turn."""
    if mode == "document":
        system = DOCUMENT_SYSTEM_PROMPT.format(
            context=context or "(no relevant document context found; answer from general knowledge and say the uploaded documents do not cover this)"
        )
    else:
        system = GENERAL_SYSTEM_PROMPT

    max_history = int(current_app.config.get("MAX_HISTORY_MESSAGES", 12))
    messages: list = [SystemMessage(content=system)]
    for message in list(history)[-max_history:]:
        if not message.content or not message.content.strip():
            continue
        role = message.role if message.role in {"user", "assistant"} else None
        if role is None:
            continue
        content = message.content.strip()
        if len(content) > 6000:
            content = content[:6000].rstrip() + " …"
        _append_history_message(messages, role, content)
    _append_history_message(messages, "user", user_text.strip())
    return messages


def build_retrieval_query(user_text: str, history: list) -> str:
    """Resolve short follow-up questions with a little recent conversation context."""
    current = user_text.strip()
    previous = [m for m in history if m.role in {"user", "assistant"} and (m.content or "").strip()]
    if not previous:
        return current
    previous_user = next((m.content.strip() for m in reversed(previous) if m.role == "user"), "")
    previous_assistant = next((m.content.strip() for m in reversed(previous) if m.role == "assistant" and m.status != "error"), "")
    word_count = len(re.findall(r"\w+", current))
    # Short questions use the earlier turn for context. Longer questions only
    # do so when they clearly point back ("what about", "explain further").
    # Pronouns count only in very short questions: "what did it cost" in a
    # longer question usually refers to a noun in that same question.
    looks_like_follow_up = (
        word_count <= 7
        or (word_count <= 9 and bool(_REFERENCE_RE.search(current)))
        or (word_count <= 24 and bool(_FOLLOW_UP_PHRASE_RE.search(current)))
    )
    if not looks_like_follow_up or not previous_user:
        return current
    parts = [previous_user[:400]]
    if previous_assistant:
        parts.append(previous_assistant[:500])
    parts.append(current)
    return "\n".join(parts)[:1600]


def is_broad_query(query: str) -> bool:
    return any(pattern.search(query or "") for pattern in _BROAD_PATTERNS)


@dataclass
class DocumentContext:
    sources: list[dict] = field(default_factory=list)
    context: str = ""
    reason: str | None = None
    retrieved_chunks: int = 0


def _completed_documents(user_id: int) -> list[Document]:
    return list(
        db.session.execute(
            db.select(Document)
            .where(Document.user_id == user_id, Document.status == Document.STATUS_COMPLETED)
            .order_by(Document.id.asc())
        )
        .scalars()
        .all()
    )


def _select_evenly(chunks: list[DocumentChunk], budget: int) -> list[DocumentChunk]:
    """Pick chunks spread across the document, including the first and last."""
    if not chunks:
        return []
    total_chars = sum(len(chunk.content) for chunk in chunks)
    if total_chars <= budget:
        return list(chunks)
    average = max(1, total_chars / len(chunks))
    slots = max(1, min(len(chunks), int(budget // average)))
    if slots == 1:
        return [chunks[0]]
    indices = sorted({round(i * (len(chunks) - 1) / (slots - 1)) for i in range(slots)})
    return [chunks[index] for index in indices]


def _broad_chunks(user_id: int, budget: int) -> list[DocumentChunk]:
    """Return evenly sampled chunks from every completed document (fair share each)."""
    rows = list(
        db.session.execute(
            db.select(DocumentChunk)
            .options(joinedload(DocumentChunk.document))
            .join(Document, DocumentChunk.document_id == Document.id)
            .where(Document.user_id == user_id, Document.status == Document.STATUS_COMPLETED)
            .order_by(Document.id.asc(), DocumentChunk.chunk_index.asc())
        )
        .scalars()
        .all()
    )
    if not rows:
        return []
    grouped: dict[int, list[DocumentChunk]] = {}
    for row in rows:
        grouped.setdefault(row.document_id, []).append(row)
    share = max(800, budget // max(1, len(grouped)))
    selected: list[DocumentChunk] = []
    for chunks in grouped.values():
        selected.extend(_select_evenly(chunks, share))
    return selected


def _build_context(chunks: list[DocumentChunk], budget: int) -> tuple[str, list[dict]]:
    sources: list[dict] = []
    source_by_key: dict[tuple[int, int], int] = {}
    blocks: list[str] = []
    used = 0
    for chunk in chunks:
        document = chunk.document
        key = (document.id, int(chunk.page_number))
        if key not in source_by_key:
            source_by_key[key] = len(sources) + 1
            sources.append(
                {
                    "index": source_by_key[key],
                    "document_id": document.id,
                    "document_name": document.original_name,
                    "page": int(chunk.page_number),
                    "url": f"/api/documents/{document.id}/file/{quote(document.original_name, safe='')}#page={int(chunk.page_number)}",
                }
            )
        ref = source_by_key[key]
        header = f"[{ref}] {document.original_name} — Page {chunk.page_number}\n"
        remaining = budget - used - len(header) - 2
        if remaining < 80:
            break
        text = chunk.content.strip()
        if len(text) > remaining:
            text = text[:remaining].rstrip()
        block = header + text
        blocks.append(block)
        used += len(block) + 2
    return "\n\n".join(blocks), sources


_KEYWORD_STOP_WORDS = frozenset(
    {
        "about", "after", "all", "also", "and", "any", "are", "as", "at", "be", "by", "can",
        "could", "did", "do", "does", "document", "documents", "file", "files", "for", "from",
        "give", "has", "have", "how", "i", "in", "is", "it", "its", "me", "my", "of", "on",
        "or", "our", "paper", "pdf", "pdfs", "please", "show", "tell", "text", "that", "the",
        "their", "them", "these", "they", "this", "those", "to", "use", "used", "using", "was",
        "we", "were", "what", "when", "where", "which", "who", "why", "will", "with", "would",
        "you", "your",
    }
)
_WORD_RE = re.compile(r"\w+", re.UNICODE)


def _keyword_terms(query_text: str) -> list[str]:
    terms: list[str] = []
    for word in _WORD_RE.findall((query_text or "").lower()):
        if len(word) < 3 or word in _KEYWORD_STOP_WORDS or word in terms:
            continue
        terms.append(word)
        if len(terms) >= 8:
            break
    return terms


def _keyword_results(user_id: int, query_text: str, limit: int) -> list[tuple[DocumentChunk, float]]:
    """Find chunks that contain the exact query terms, ranked by matched term count."""
    terms = _keyword_terms(query_text)
    if not terms:
        return []
    matches = [DocumentChunk.content.icontains(term, autoescape=True) for term in terms]
    match_count = sum((case((match, 1), else_=0) for match in matches), 0)
    statement = (
        db.select(DocumentChunk, match_count.label("matches"))
        .options(joinedload(DocumentChunk.document))
        .join(Document, DocumentChunk.document_id == Document.id)
        .where(
            Document.user_id == user_id,
            Document.status == Document.STATUS_COMPLETED,
            or_(*matches),
        )
        .order_by(match_count.desc(), DocumentChunk.id.asc())
        .limit(limit)
    )
    rows = db.session.execute(statement).all()
    return [(row[0], float(row[1]) / len(terms)) for row in rows]


def _vector_results(
    user_id: int, query_text: str, candidate_k: int, threshold: float
) -> list[tuple[DocumentChunk, float]]:
    query_vector = get_embedding_service().embed_query(query_text)
    results = get_vector_store().search(user_id, query_vector, candidate_k)
    return [
        (chunk, score)
        for chunk, score in results
        if score >= threshold and chunk.document.user_id == user_id
    ]


def _fuse_results(
    *rankings: list[tuple[DocumentChunk, float]],
) -> list[tuple[DocumentChunk, float]]:
    """Combine ranked lists with reciprocal rank fusion."""
    fused: dict[int, tuple[DocumentChunk, float]] = {}
    for ranking in rankings:
        for rank, (chunk, _score) in enumerate(ranking, start=1):
            contribution = 1.0 / (60 + rank)
            existing = fused.get(chunk.id)
            if existing is None:
                fused[chunk.id] = (chunk, contribution)
            else:
                fused[chunk.id] = (existing[0], existing[1] + contribution)
    return sorted(fused.values(), key=lambda item: item[1], reverse=True)


def _search_chunks(
    user_id: int, query_text: str, top_k: int, candidate_k: int, threshold: float, budget: int
) -> list[DocumentChunk]:
    """Return up to top_k relevant chunks using vector and keyword search."""
    vector_results = _vector_results(user_id, query_text, candidate_k, threshold)
    keyword_results = _keyword_results(user_id, query_text, candidate_k)
    ranked = _fuse_results(vector_results, keyword_results)
    chosen: list[DocumentChunk] = []
    used_chars = 0
    for chunk, _score in ranked:
        if len(chosen) >= top_k:
            break
        if chosen and used_chars + len(chunk.content) > budget:
            continue
        chosen.append(chunk)
        used_chars += len(chunk.content)
    return chosen


def prepare_document_context(user_id: int, query: str, history: list) -> DocumentContext:
    """Retrieve relevant, user-owned document chunks and format them with citations."""
    cfg = current_app.config
    budget = int(cfg.get("RAG_MAX_CONTEXT_CHARS", 14000))

    documents = _completed_documents(user_id)
    if not documents:
        return DocumentContext(reason="no_documents")

    selected: list[DocumentChunk] = []
    if is_broad_query(query):
        selected = _broad_chunks(user_id, budget)
        context, sources = _build_context(selected, budget)
        if not context.strip():
            return DocumentContext(reason="no_relevant_context")
        return DocumentContext(sources=sources, context=context, retrieved_chunks=len(selected))

    top_k = int(cfg.get("RAG_TOP_K", 6))
    candidate_k = max(top_k, int(cfg.get("RAG_CANDIDATE_K", 14)))
    threshold = float(cfg.get("RAG_SCORE_THRESHOLD", 0.28))

    retrieval_query = build_retrieval_query(query, history)
    chosen = _search_chunks(user_id, retrieval_query, top_k, candidate_k, threshold, budget)
    if not chosen and retrieval_query != query.strip():
        # The rewritten follow-up query can be pulled off topic by earlier
        # turns. Fall back to the question as typed before giving up.
        chosen = _search_chunks(user_id, query.strip(), top_k, candidate_k, threshold, budget)
    if not chosen:
        return DocumentContext(reason="no_relevant_context", retrieved_chunks=0)

    context, sources = _build_context(chosen, budget)
    if not context.strip():
        return DocumentContext(reason="no_relevant_context", retrieved_chunks=0)
    return DocumentContext(sources=sources, context=context, retrieved_chunks=len(chosen))
