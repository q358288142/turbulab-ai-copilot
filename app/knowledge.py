"""Persona loader, Markdown/text knowledge base, and continuous experience bank with Chinese BM25 retrieval."""

from __future__ import annotations

import json
import math
import re
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


_CN_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_EN_WORD_RE = re.compile(r"[a-zA-Z0-9_]+")


def tokenize_zh_en(text: str) -> list[str]:
    """Lightweight Chinese (unigram + bigram) and English tokenizer with zero external NLP dependencies."""
    if not text:
        return []
    tokens: list[str] = []
    for word in _EN_WORD_RE.findall(text.lower()):
        tokens.append(word)
    for run in _CN_RUN_RE.findall(text):
        for ch in run:
            tokens.append(ch)
        for i in range(len(run) - 1):
            tokens.append(run[i : i + 2])
    return tokens


def _bm25_rank(
    query: str,
    docs: list[str],
    top_k: int = 4,
    k1: float = 1.5,
    b: float = 0.75,
) -> list[tuple[int, float]]:
    if not docs or not query.strip():
        return []

    q_tokens = tokenize_zh_en(query)
    if not q_tokens:
        return []

    doc_tokens = [tokenize_zh_en(d) for d in docs]
    n_docs = len(docs)
    avgdl = sum(len(t) for t in doc_tokens) / max(1, n_docs)

    df: Counter[str] = Counter()
    for tokens in doc_tokens:
        for tok in set(tokens):
            df[tok] += 1

    scores: list[tuple[int, float]] = []
    q_counts = Counter(q_tokens)

    for idx, tokens in enumerate(doc_tokens):
        if not tokens:
            continue
        tf = Counter(tokens)
        dl = len(tokens)
        score = 0.0
        for tok, q_freq in q_counts.items():
            if tok not in tf:
                continue
            idf = math.log(1.0 + (n_docs - df[tok] + 0.5) / (df[tok] + 0.5))
            # Slightly boost 2-char Chinese bigrams and English words over single Chinese chars
            weight = 1.6 if len(tok) >= 2 else 0.7
            freq = tf[tok]
            denom = freq + k1 * (1.0 - b + b * dl / max(1.0, avgdl))
            score += weight * idf * (freq * (k1 + 1.0) / denom) * min(q_freq, 3)
        if score > 0.0:
            scores.append((idx, round(score, 4)))

    scores.sort(key=lambda item: item[1], reverse=True)
    return scores[:top_k]


@dataclass
class KnowledgeChunk:
    source: str
    title: str
    content: str


@dataclass
class ExperienceItem:
    id: str
    question: str
    good_reply: str
    bad_reply: str = ""
    tags: list[str] = field(default_factory=list)
    note: str = ""
    source: str = "manual"
    created_at: int = field(default_factory=lambda: int(time.time()))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "question": self.question,
            "bad_reply": self.bad_reply,
            "good_reply": self.good_reply,
            "tags": self.tags,
            "note": self.note,
            "source": self.source,
            "created_at": self.created_at,
        }


class KnowledgeBase:
    """Manages persona.md, knowledge/*.md|txt chunks, and experience.json."""

    def __init__(
        self,
        persona_path: Path,
        knowledge_dir: Path,
        experience_path: Path,
    ) -> None:
        self.persona_path = persona_path
        self.knowledge_dir = knowledge_dir
        self.experience_path = experience_path
        self.knowledge_dir.mkdir(parents=True, exist_ok=True)
        self.chunks: list[KnowledgeChunk] = []
        self.experiences: list[ExperienceItem] = []
        self.reload()

    def reload(self) -> None:
        self.chunks = self._load_knowledge_chunks()
        self.experiences = self._load_experiences()

    def get_persona(self) -> str:
        if not self.persona_path.exists():
            return ""
        return self.persona_path.read_text(encoding="utf-8").strip()

    def save_persona(self, content: str) -> None:
        self.persona_path.parent.mkdir(parents=True, exist_ok=True)
        self.persona_path.write_text(content.strip() + "\n", encoding="utf-8")

    def list_knowledge_files(self) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        for path in sorted(self.knowledge_dir.glob("*")):
            if path.is_file() and path.suffix.lower() in {".md", ".txt"}:
                files.append(
                    {
                        "name": path.name,
                        "size": path.stat().st_size,
                        "content": path.read_text(encoding="utf-8"),
                    }
                )
        return files

    def save_knowledge_file(self, filename: str, content: str) -> str:
        safe_name = Path(filename).name
        if not safe_name.endswith((".md", ".txt")):
            safe_name += ".md"
        target = self.knowledge_dir / safe_name
        target.write_text(content.strip() + "\n", encoding="utf-8")
        self.chunks = self._load_knowledge_chunks()
        return safe_name

    def delete_knowledge_file(self, filename: str) -> bool:
        safe_name = Path(filename).name
        target = self.knowledge_dir / safe_name
        if target.exists() and target.is_file():
            target.unlink()
            self.chunks = self._load_knowledge_chunks()
            return True
        return False

    def _load_knowledge_chunks(self) -> list[KnowledgeChunk]:
        chunks: list[KnowledgeChunk] = []
        for path in sorted(self.knowledge_dir.glob("*")):
            if not path.is_file() or path.suffix.lower() not in {".md", ".txt"}:
                continue
            text = path.read_text(encoding="utf-8").strip()
            if not text:
                continue
            sections = re.split(r"(?m)^(?=#{1,3}\s+)", text)
            for section in sections:
                sec = section.strip()
                if not sec:
                    continue
                lines = sec.splitlines()
                title = lines[0].lstrip("#").strip() if lines[0].startswith("#") else path.stem
                body = "\n".join(lines[1:]).strip() if lines[0].startswith("#") else sec
                if not body:
                    continue
                # Split very long sections by paragraph blocks (~600 chars)
                if len(body) <= 700:
                    chunks.append(KnowledgeChunk(source=path.name, title=title, content=body))
                else:
                    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
                    buf = ""
                    for para in paragraphs:
                        if buf and len(buf) + len(para) > 650:
                            chunks.append(KnowledgeChunk(source=path.name, title=title, content=buf))
                            buf = para
                        else:
                            buf = f"{buf}\n\n{para}".strip() if buf else para
                    if buf:
                        chunks.append(KnowledgeChunk(source=path.name, title=title, content=buf))
        return chunks

    def _load_experiences(self) -> list[ExperienceItem]:
        if not self.experience_path.exists():
            return []
        try:
            raw = json.loads(self.experience_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return []
        items: list[ExperienceItem] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            if not entry.get("question") or not entry.get("good_reply"):
                continue
            items.append(
                ExperienceItem(
                    id=str(entry.get("id") or f"exp-{uuid.uuid4().hex[:8]}"),
                    question=str(entry["question"]).strip(),
                    good_reply=str(entry["good_reply"]).strip(),
                    bad_reply=str(entry.get("bad_reply") or "").strip(),
                    tags=[str(t).strip() for t in (entry.get("tags") or []) if str(t).strip()],
                    note=str(entry.get("note") or "").strip(),
                    source=str(entry.get("source") or "manual"),
                    created_at=int(entry.get("created_at") or int(time.time())),
                )
            )
        return items

    def _save_experiences(self) -> None:
        self.experience_path.parent.mkdir(parents=True, exist_ok=True)
        payload = [item.to_dict() for item in self.experiences]
        tmp = self.experience_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.experience_path)

    def list_experiences(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in reversed(self.experiences)]

    def add_experience(
        self,
        *,
        question: str,
        good_reply: str,
        bad_reply: str = "",
        tags: list[str] | None = None,
        note: str = "",
        source: str = "manual",
    ) -> ExperienceItem:
        item = ExperienceItem(
            id=f"exp-{uuid.uuid4().hex[:8]}",
            question=question.strip(),
            good_reply=good_reply.strip(),
            bad_reply=bad_reply.strip(),
            tags=[t.strip() for t in (tags or []) if t.strip()],
            note=note.strip(),
            source=source,
            created_at=int(time.time()),
        )
        self.experiences.append(item)
        self._save_experiences()
        return item

    def delete_experience(self, exp_id: str) -> bool:
        before = len(self.experiences)
        self.experiences = [e for e in self.experiences if e.id != exp_id]
        if len(self.experiences) != before:
            self._save_experiences()
            return True
        return False

    def search_knowledge(self, query: str, top_k: int = 4) -> list[dict[str, Any]]:
        docs = [f"{c.title}\n{c.content}" for c in self.chunks]
        ranked = _bm25_rank(query, docs, top_k=top_k)
        return [
            {
                "source": self.chunks[idx].source,
                "title": self.chunks[idx].title,
                "content": self.chunks[idx].content,
                "score": score,
            }
            for idx, score in ranked
        ]

    def search_experiences(self, query: str, top_k: int = 4) -> list[dict[str, Any]]:
        docs = [
            f"{e.question} {' '.join(e.tags)} {e.note}"
            for e in self.experiences
        ]
        ranked = _bm25_rank(query, docs, top_k=top_k)
        return [
            {**self.experiences[idx].to_dict(), "score": score}
            for idx, score in ranked
        ]
