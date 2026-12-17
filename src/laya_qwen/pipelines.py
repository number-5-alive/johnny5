"""Answering pipelines, one per design stage. Each takes a question and returns an Answer."""

import re
from dataclasses import dataclass, field

from . import ollama


@dataclass
class Answer:
    text: str
    # True = verified, False = labelled unverified guess, None = pipeline doesn't verify.
    verified: bool | None = None
    meta: dict = field(default_factory=dict)


def baseline(question: str) -> Answer:
    """Stage 1: qwen3.6 alone, thinking on, no retrieval or checking."""
    r = ollama.chat(
        [{"role": "user", "content": question}],
        think=True,
        options={**ollama.THINKING_OPTIONS, "num_ctx": 16384, "num_predict": 12000},
    )
    return Answer(
        text=r.content,
        meta={
            "seconds": round(r.seconds, 1),
            "eval_tokens": r.eval_count,
            "thinking_chars": len(r.thinking),
            "done_reason": r.done_reason,
        },
    )


RAG_PROMPT = """Here are passages from Wikipedia that may be relevant:

{passages}

Question: {question}

Use the passages where they are relevant. Answer the question directly."""


_retrievers: dict = {}


def default_retriever(config=None):
    """Stage 2 retriever by default; pass a RetrievalConfig for other variants. Cached per config."""
    from .retrieval import STAGE2, WikiIndexRetriever  # needs the index, which only exists on argo

    config = config or STAGE2
    if config not in _retrievers:
        _retrievers[config] = WikiIndexRetriever(config=config)
    return _retrievers[config]


def adopted_config():
    """Stage 2.1 permanent fixes: title match + query normalization (never lost a question on 500 dev)."""
    from .retrieval import RetrievalConfig

    return RetrievalConfig(normalize_query=True, expand_titles=True)


def rag_messages(question: str, hits) -> list[dict]:
    passages = "\n\n".join(f"[{i}] {p.title}\n{p.text}" for i, p in enumerate(hits, 1))
    return [{"role": "user", "content": RAG_PROMPT.format(passages=passages or "(none found)", question=question)}]


def passages_meta(hits) -> dict:
    return {
        "titles": [p.title for p in hits],
        "passages": [
            {"id": p.passage_id, "page_id": p.page_id, "source": p.source, "score": round(p.score, 4)} for p in hits
        ],
    }


def rag(question: str, k: int = 5, config=None) -> Answer:
    """Stage 2: retrieve Wikipedia passages, then qwen3.6 answers with them in context."""
    hits = default_retriever(config).search(question, k=k)
    r = ollama.chat(
        rag_messages(question, hits),
        think=True,
        options={**ollama.THINKING_OPTIONS, "num_ctx": 16384, "num_predict": 12000},
    )
    return Answer(
        text=r.content,
        meta={
            "seconds": round(r.seconds, 1),
            "eval_tokens": r.eval_count,
            "thinking_chars": len(r.thinking),
            "done_reason": r.done_reason,
            **passages_meta(hits),
        },
    )


# Stage 3: agreement check across independent drafts.
N_DRAFTS = 5
AGREE = 4  # drafts that must share an answer (or a refusal) for it to count as verified
DRAFT_TOKENS = 3000  # thinking + answer per draft; ~97% of stage 2 answers fit
DRAFT_DEADLINE = 480  # seconds; stop drafting and decide with what we have (10-minute budget overall)

CLUSTER_PROMPT = """Question: {question}

Below are {n} independent responses to this question.

{responses}

For each response, extract the short final answer it commits to (a name, date, number or short phrase). Use null if the response declines, says the information is unavailable, or doesn't commit to an answer.
Then group the responses whose extracted answers mean the same thing (same entity or value, ignoring wording, formatting and extra detail). Every response with a non-null answer must be in exactly one group; use 0-based response indices."""

CLUSTER_SCHEMA = {
    "type": "object",
    "properties": {
        "answers": {"type": "array", "items": {"type": ["string", "null"]}},
        "groups": {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}},
    },
    "required": ["answers", "groups"],
}

DECLINE_TEXT = "I couldn't find a reliable answer to this question in the available sources."
UNVERIFIED_PREFIX = "Unverified best guess (independent drafts disagreed): "


def generate_drafts(question: str, hits, n: int = N_DRAFTS, options: dict | None = None, deadline: float | None = None,
                    on_draft=None):
    """Independent drafts from the same passages. Sampling (temperature 1.0, top_p 0.95, top_k 20, no seed)
    is what makes them independent; Ollama runs qwen3.6 one request at a time, so they are sequential."""
    import time

    opts = options or {**ollama.THINKING_OPTIONS, "num_ctx": 16384, "num_predict": DRAFT_TOKENS}
    start = time.monotonic()
    drafts = []
    for _ in range(n):
        if deadline is not None and drafts and time.monotonic() - start > deadline:
            break
        drafts.append(ollama.chat(rag_messages(question, hits), think=True, options=opts))
        if on_draft:
            on_draft(len(drafts), n)
    return drafts


def cluster(question: str, texts: list[str]) -> tuple[list[str | None], list[list[int]]]:
    """qwen (thinking off) extracts each draft's short answer and groups equivalent ones."""
    import json

    responses = "\n\n".join(f"Response {i}:\n{t or '(empty)'}" for i, t in enumerate(texts))
    r = ollama.chat(
        [{"role": "user", "content": CLUSTER_PROMPT.format(question=question, n=len(texts), responses=responses)}],
        think=False,
        options={**ollama.GRADER_OPTIONS, "num_ctx": 16384, "num_predict": 1000},
        format=CLUSTER_SCHEMA,
    )
    data = json.loads(r.content)
    answers = (list(data["answers"]) + [None] * len(texts))[: len(texts)]
    # Keep only valid, non-null indices, each in one group; anything left over becomes its own group.
    seen: set[int] = set()
    groups = []
    for g in data["groups"]:
        g = [i for i in dict.fromkeys(g) if 0 <= i < len(texts) and answers[i] is not None and i not in seen]
        seen.update(g)
        if g:
            groups.append(g)
    groups += [[i] for i, a in enumerate(answers) if a is not None and i not in seen]
    return answers, sorted(groups, key=lambda g: (-len(g), g[0]))


def decide(texts: list[str], answers: list[str | None], groups: list[list[int]], cluster_failed: bool = False):
    """Stage 3 decision rule, shared by the pipeline and any grouping replay (stage 4).

    Returns (decision, text, verified, chosen_draft) where chosen_draft is the index of the draft whose text is
    returned, or None for a decline."""
    declined = sum(a is None for a in answers)
    top = groups[0] if groups else []
    if cluster_failed:
        first = next((i for i, t in enumerate(texts) if t), None)
        if first is None:
            return "cluster_error", DECLINE_TEXT, False, None
        return "cluster_error", UNVERIFIED_PREFIX + texts[first], False, first
    if len(top) >= AGREE:
        # Agreement only: verified stays False here; decide_with_evidence() upgrades it when the claims check out.
        return "agreed_answer", texts[top[0]], False, top[0]
    if declined >= AGREE or not top:
        # A decline is an abstention, not a verified answer.
        return ("agreed_decline" if declined >= AGREE else "all_declined"), DECLINE_TEXT, False, None
    return "unverified_guess", UNVERIFIED_PREFIX + texts[top[0]], False, top[0]


# --- Claim evidence (Findings 01 + 04): agreement between drafts is not verification. -----------------------
# An agreed answer is labelled verified only when every factual claim in the chosen draft is backed by a sentence
# in one retrieved passage. The check is deterministic and lexical (no extra model call) and fails closed: any
# unsupported claim, contradiction, missing evidence or checker error means "not verified". A failed check
# qualifies the answer (text kept, label withheld, gaps named); it never edits the answer text.

_SENT = re.compile(r"(?<=[.!?])\s+(?=[\"'(\[]?[A-Z0-9])")
_TOK = re.compile(r"\d[\d,]*(?:\.\d+)?|[A-Za-z][A-Za-z'\-]*")
_STOP = {
    "a", "an", "the", "it", "its", "this", "that", "these", "those", "there", "here", "in", "on", "at", "of", "for",
    "to", "by", "with", "from", "and", "or", "but", "as", "is", "are", "was", "were", "be", "been", "has", "have",
    "had", "he", "she", "they", "we", "you", "i", "his", "her", "their", "our", "your", "yes", "no", "not",
    "also", "which", "who", "whom", "what", "when", "where", "while", "about", "according", "approximately",
    "around", "some", "most", "many", "more", "than", "into", "over", "under", "after", "before", "during",
    "however", "because", "since", "so", "if", "then", "both", "each", "other", "such", "only", "very", "known",
}


def _pf(p, name, default=None):
    """Field from a Passage object or a code-shelf dict."""
    return p.get(name, default) if isinstance(p, dict) else getattr(p, name, default)


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT.split(text or "") if s.strip()]


def _tokens(s: str):
    """(key tokens, content words). Key tokens: numbers (commas dropped) and capitalised non-stopwords, lowercased.
    Content words: other lowercase words of 4+ letters that are not stopwords."""
    key, content = set(), set()
    for t in _TOK.findall(s):
        if t[0].isdigit():
            key.add(t.replace(",", "").rstrip("."))
        elif t.lower() in _STOP:
            continue
        elif t[0].isupper():
            key.add(t.lower())
        elif len(t) >= 4:
            content.add(t.lower())
    return key, content


def _words(s: str) -> set[str]:
    return {t.replace(",", "").rstrip(".") if t[0].isdigit() else t.lower() for t in _TOK.findall(s)}


def check_claims(text: str, hits) -> dict:
    """Split the answer into sentence claims and look for a supporting passage sentence for each.

    A claim is supported when one passage sentence contains all of its key tokens (names, numbers) and at least
    half of its other content words. Each claim records the span, passage id, source version, authority,
    freshness (revision date) and any contradicting spans (same names, different numbers)."""
    psents = []
    for p in hits or []:
        for s in _sentences(_pf(p, "text", "") or ""):
            psents.append((p, s, _words(s)))
    claims = []
    for c in _sentences(text):
        key, content = _tokens(c)
        if not key:
            continue  # no names or numbers: connective filler, not a checkable factual claim
        rec = {"claim": c, "supported": False, "passage_id": None, "span": None, "source_version": None,
               "authority": None, "freshness": None, "title": None, "contradictions": []}
        nums = {k for k in key if k[0].isdigit()}
        names = key - nums
        for p, s, words in psents:
            if key <= words and (not content or len(content & words) >= len(content) / 2):
                if not rec["supported"]:
                    src = _pf(p, "source", "") or ""
                    rec.update(supported=True, span=s, source_version=src or None,
                               authority=src.split("-")[0].split(":")[0] or None,
                               passage_id=_pf(p, "passage_id") or _pf(p, "doc") or _pf(p, "id"),
                               freshness=_pf(p, "rev_date"), title=_pf(p, "title"))
            elif nums and names and names <= words:
                other = {w for w in words if w[0].isdigit()} - nums
                if other and not (nums & words):
                    rec["contradictions"].append(
                        {"passage_id": _pf(p, "passage_id") or _pf(p, "doc") or _pf(p, "id"), "span": s})
        claims.append(rec)
    gaps = [r["claim"] for r in claims if not r["supported"]]
    conflicts = [r["claim"] for r in claims if r["contradictions"]]
    return {"claims": claims, "supported_all": bool(claims) and not gaps and not conflicts,
            "gaps": gaps, "conflicts": conflicts, "error": None}


def evidence_passed(evidence) -> bool:
    return bool(evidence and evidence.get("supported_all") and not evidence.get("error")
                and not evidence.get("conflicts"))


def decide_with_evidence(texts, answers, groups, cluster_failed=False, hits=None):
    """decide() plus the claim check. Returns (decision, text, verified, chosen_draft, evidence).

    verified is True only for an agreed answer whose evidence check passed; evidence is None when no answer was
    agreed (guesses and declines are never verified)."""
    decision, text, verified, chosen = decide(texts, answers, groups, cluster_failed)
    evidence = None
    if decision == "agreed_answer":
        try:
            evidence = check_claims(texts[chosen], hits)
        except Exception as e:  # a broken checker must never produce a Verified label
            evidence = {"claims": [], "supported_all": False, "gaps": [], "conflicts": [],
                        "error": f"{type(e).__name__}: {e}"}
        verified = evidence_passed(evidence)
    return decision, text, verified, chosen, evidence


def outcome_of(chosen) -> str:
    """Run-record outcome: 'answered' when a draft's text is returned, 'abstained' for a decline."""
    return "abstained" if chosen is None else "answered"


def agree(question: str, k: int = 5, config=None) -> Answer:
    """Stage 3: retrieval (as stage 2) + 5 sampled drafts; verified only if 4 of 5 agree."""
    import time

    start = time.monotonic()
    hits = default_retriever(config).search(question, k=k)
    drafts = generate_drafts(question, hits, deadline=DRAFT_DEADLINE)
    texts = [d.content for d in drafts]
    meta = {
        "drafts": len(drafts),
        "draft_tokens": [d.eval_count for d in drafts],
        "draft_done": [d.done_reason for d in drafts],
        "draft_texts": texts,  # kept so the grouping can be replayed by another checker (stage 4)
        **passages_meta(hits),
    }
    t0 = time.monotonic()
    try:
        answers, groups = cluster(question, texts)
    except Exception as e:  # unparseable clustering: fall back to an unverified guess
        answers, groups = [None] * len(texts), []
        meta["cluster_error"] = f"{type(e).__name__}: {e}"
    meta["cluster_seconds"] = round(time.monotonic() - t0, 3)
    meta.update(answers=answers, groups=groups, declined=sum(a is None for a in answers))

    decision, text, verified, chosen, evidence = decide_with_evidence(texts, answers, groups,
                                                                      "cluster_error" in meta, hits)
    meta.update(decision=decision, chosen_draft=chosen, outcome=outcome_of(chosen), evidence=evidence,
                seconds=round(time.monotonic() - start, 1))
    return Answer(text=text, verified=verified, meta=meta)


PIPELINES = {"baseline": baseline, "rag": rag, "agree": agree}
# Stage 2.1 variants: adopted retrieval fixes at different k (passages given to qwen).
for _k in (5, 10, 15, 20):
    PIPELINES[f"rag21_k{_k}"] = lambda q, _k=_k: rag(q, k=_k, config=adopted_config())
    PIPELINES[f"agree21_k{_k}"] = lambda q, _k=_k: agree(q, k=_k, config=adopted_config())
