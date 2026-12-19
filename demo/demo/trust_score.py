"""Lightweight zero-download Answer Trust Score and SQLite replay store."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from typing import Any

REPLAY_DB_PATH = os.getenv("REPLAY_DB_PATH", "/tmp/aether_replay.db")

_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "for",
        "from", "get", "has", "have", "i", "if", "in", "is", "it", "may", "my",
        "of", "on", "or", "our", "please", "should", "that", "the", "this", "to",
        "we", "will", "with", "you", "your", "when", "where", "how", "what",
    }
)
_WORD_RE = re.compile(r"[a-z0-9]+")


def _content_tokens(text: str) -> set[str]:
    return {t for t in _WORD_RE.findall(text.lower()) if t not in _STOPWORDS and len(t) > 1}


def compute_trust_score(
    answer: str,
    documents: list[dict[str, str]],
    *,
    is_poor_retrieval: bool = False,
    silent_failure: bool = False,
    failure_reason: str | None = None,
    prompt_version: str = "v1",
) -> dict[str, Any]:
    """Compute a 0–100 token-overlap grounding trust score with fault penalties."""
    reasons: list[str] = []
    answer_clean = answer.strip()
    if not answer_clean:
        return {
            "score": 0,
            "band": "low",
            "label": "Untrusted — Empty Answer",
            "reasons": ["empty_answer"],
        }

    doc_text = " ".join(f"{d.get('title', '')} {d.get('content', '')}" for d in documents)
    ans_tokens = _content_tokens(answer_clean)
    doc_tokens = _content_tokens(doc_text)

    if not documents:
        overlap = 0.0
        reasons.append("empty_retrieval")
        score = 35
    else:
        overlap = (len(ans_tokens & doc_tokens) / len(ans_tokens)) if ans_tokens else 0.0
        # Map 0.0..0.55 token overlap cleanly into 30..100 grounding score.
        score = round(30 + 70 * min(1.0, overlap / 0.55))
        if overlap < 0.25:
            reasons.append("low_token_overlap")

    if is_poor_retrieval:
        score -= 35
        reasons.append("poor_retrieval")

    if silent_failure:
        score -= 35
        reasons.append(failure_reason or "silent_failure")

    if failure_reason == "v2_regression":
        score -= 10
    elif prompt_version == "v2" and overlap < 0.45:
        reasons.append("v2_drift")

    score = max(0, min(100, int(score)))
    if score >= 80:
        band, label = "high", "Grounded"
    elif score >= 50:
        band, label = "medium", "Partial Grounding"
    else:
        band, label = "low", "Low Trust"

    if not reasons:
        reasons.append("grounded_overlap")

    return {
        "score": score,
        "band": band,
        "label": label,
        "reasons": reasons,
    }


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(REPLAY_DB_PATH, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_replay_db() -> None:
    """Ensure the SQLite replay table exists."""
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS incidents (
                trace_id TEXT PRIMARY KEY,
                route TEXT NOT NULL,
                question TEXT NOT NULL,
                prompt_version TEXT NOT NULL,
                trust_score INTEGER NOT NULL,
                trust_band TEXT NOT NULL,
                doc_ids TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.commit()


def save_incident(
    trace_id: str,
    route: str,
    question: str,
    prompt_version: str,
    trust_score: int,
    trust_band: str,
    doc_ids: list[str],
) -> None:
    """Persist a /rag or /agent request snapshot for deterministic replay."""
    if not trace_id:
        return
    with _connect() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO incidents
                (trace_id, route, question, prompt_version, trust_score, trust_band, doc_ids, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trace_id,
                route,
                question,
                prompt_version,
                int(trust_score),
                trust_band,
                json.dumps(doc_ids),
                time.time(),
            ),
        )
        conn.commit()


def load_incident(trace_id: str) -> dict[str, Any] | None:
    """Fetch a stored incident by trace_id, or None if not found."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM incidents WHERE trace_id = ?",
            (trace_id,),
        ).fetchone()
    if row is None:
        return None
    return {
        "trace_id": row["trace_id"],
        "route": row["route"],
        "question": row["question"],
        "prompt_version": row["prompt_version"],
        "trust_score": int(row["trust_score"]),
        "trust_band": row["trust_band"],
        "doc_ids": json.loads(row["doc_ids"]),
        "created_at": row["created_at"],
    }
