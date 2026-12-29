"""Interview report generation.

Called (via the `interview-report` Lambda) once the agent has uploaded
`interviews/<id>/transcript.json`. Produces the `precise` (structured scores)
and `detailed` (Markdown) report that the web ResultsPage and the Android app render.
"""

import json
import logging

from groq import AsyncGroq

from src.config.settings import settings

logger = logging.getLogger(__name__)

# Groq retired llama-3.3-70b-versatile; gpt-oss-120b is a reasoning model, so
# max_tokens must leave room for its reasoning on top of the JSON answer.
REPORT_MODEL = "openai/gpt-oss-120b"

_client: AsyncGroq | None = None


def _get_client() -> AsyncGroq:
    global _client
    if _client is None:
        _client = AsyncGroq(api_key=settings.groq_api_key)
    return _client


REPORT_PROMPT = """You are a senior technical interviewer writing the assessment of a mock interview.

ROLE
Title: {job_title}
Company: {company}
Level: {experience_level}
Skills required: {skills}
Difficulty: {difficulty}
Focus areas: {focus_areas}
Planned duration: {planned_minutes} minutes. Actual duration: {actual_minutes} minutes.

TRANSCRIPT (interviewer = AI interviewer, candidate = person being assessed)
{transcript}

CODE SUBMISSIONS
{code_submissions}

SYSTEM DESIGN WHITEBOARD SUBMISSIONS
{whiteboard_submissions}

Assess ONLY what the candidate actually said or submitted. If the interview was very short or the
candidate barely spoke, give low scores, say so plainly in the summary, and do not invent strengths.
Scores are integers from 0 to 100.

Return a JSON object with EXACTLY these fields:
{{
  "overall_score": int,
  "job_fit_score": int,
  "communication_score": int,
  "technical_score": int,
  "behavioral_score": int,
  "problem_solving_score": int,
  "confidence_score": int,
  "summary": "2-4 sentence overall assessment",
  "recommendation": "one of: strong_hire, hire, maybe, no_hire",
  "skill_assessments": [{{"skill": "string", "score": int, "comment": "one sentence of evidence"}}],
  "strengths": ["specific strength with evidence"],
  "weaknesses": ["specific gap with evidence"],
  "malpractice_flags": [{{"type": "snake_case", "severity": "low|medium|high", "timestamp_approx": "mm:ss or 'throughout'", "description": "string"}}],
  "graph_data": {{
    "radar": {{"labels": ["Technical", "Communication", "Behavioral", "Problem Solving", "Confidence"], "values": [int, int, int, int, int]}},
    "timeline": [{{"phase": "e.g. Introduction / Technical / Coding / Wrap-up", "duration_pct": int, "performance": int}}],
    "skill_bars": [{{"skill": "string", "score": int}}]
  }},
  "detailed_report": "Markdown report with sections: ## Overview, ## Technical Assessment, ## Communication, ## Coding Round, ## Recommendations for Improvement"
}}

Rules:
- skill_assessments and skill_bars cover the role's key skills that were actually probed (max 8).
- malpractice_flags only for things evident in the transcript (e.g. reading answers, long unexplained silences); otherwise [].
- timeline duration_pct values sum to 100.
- Return ONLY the JSON object."""


def _fmt_transcript(turns: list[dict]) -> str:
    lines = []
    for t in turns:
        ts = t.get("timestamp")
        prefix = f"[{int(ts // 60):02d}:{int(ts % 60):02d}] " if isinstance(ts, (int, float)) else ""
        lines.append(f"{prefix}{t.get('role', 'unknown')}: {t.get('text', '').strip()}")
    return "\n".join(lines) or "(no conversation was recorded)"


def _fmt_code(submissions: list[dict]) -> str:
    if not submissions:
        return "(none)"
    return "\n\n".join(
        f"Submission {i + 1} ({s.get('language', 'unknown')}):\n{s.get('code', '')[:4000]}\nOutput: {s.get('output', '')[:500]}"
        for i, s in enumerate(submissions)
    )


def _fmt_whiteboard(submissions: list[dict]) -> str:
    if not submissions:
        return "(none)"
    return "\n".join(
        f"- '{s.get('question_title', 'System design')}': diagram with {s.get('element_count', 0)} elements"
        + (f". Interviewer's notes: {s['notes']}" if s.get("notes") else "")
        for s in submissions
    )


async def generate_report(interview: dict, payload: dict) -> tuple[dict, str]:
    """Return (precise, detailed_markdown) for an interview."""
    job = interview.get("job_details") or {}
    ctx = interview.get("interview_context") or {}
    i_settings = interview.get("interview_settings") or {}
    duration = payload.get("duration_seconds") or 0

    prompt = REPORT_PROMPT.format(
        job_title=job.get("job_title", "Unknown"),
        company=job.get("company", "Unknown"),
        experience_level=job.get("experience_level", "mid"),
        skills=", ".join(job.get("skills", [])) or "Not specified",
        difficulty=ctx.get("difficulty_level", "medium"),
        focus_areas=", ".join(ctx.get("focus_areas", [])) or "general",
        planned_minutes=i_settings.get("duration", "30"),
        actual_minutes=round(duration / 60, 1),
        transcript=_fmt_transcript(payload.get("transcript", []))[:60000],
        code_submissions=_fmt_code(payload.get("code_submissions", [])),
        whiteboard_submissions=_fmt_whiteboard(payload.get("whiteboard_submissions", [])),
    )

    data = await _complete_json(prompt)

    detailed = data.pop("detailed_report", "") or ""
    precise = _normalise(data)
    return precise, detailed


async def _complete_json(prompt: str, attempts: int = 2) -> dict:
    """Ask the model for the report JSON and parse it.

    Groq's strict json_object mode rejects otherwise-usable answers when the long
    Markdown field trips its validator, so the JSON is extracted and parsed here.
    """
    last_error: Exception | None = None
    for _ in range(attempts):
        completion = await _get_client().chat.completions.create(
            model=REPORT_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": "You are a precise, fair interview assessor. Reply with one JSON object only. "
                    "Inside JSON strings, escape newlines as \\n and quotes as \\\".",
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            max_tokens=8000,
        )
        raw = (completion.choices[0].message.content or "").strip()
        start, end = raw.find("{"), raw.rfind("}") + 1
        try:
            return json.loads(raw[start:end] if start != -1 and end > start else raw, strict=False)
        except json.JSONDecodeError as e:
            last_error = e
            logger.warning("Report JSON parse failed, retrying: %s", e)
    raise ValueError(f"Model did not return valid report JSON: {last_error}")


def _clamp(v) -> int:
    try:
        return max(0, min(100, int(round(float(v)))))
    except (TypeError, ValueError):
        return 0


def _normalise(data: dict) -> dict:
    """Coerce the model output into the exact shape the clients expect."""
    score_keys = [
        "overall_score", "job_fit_score", "communication_score", "technical_score",
        "behavioral_score", "problem_solving_score", "confidence_score",
    ]
    precise = {k: _clamp(data.get(k)) for k in score_keys}
    precise["summary"] = str(data.get("summary", ""))
    rec = str(data.get("recommendation", "maybe")).lower().replace(" ", "_")
    precise["recommendation"] = rec if rec in {"strong_hire", "hire", "maybe", "no_hire"} else "maybe"
    precise["skill_assessments"] = [
        {"skill": str(s.get("skill", "")), "score": _clamp(s.get("score")), "comment": str(s.get("comment", ""))}
        for s in data.get("skill_assessments", []) if isinstance(s, dict)
    ]
    precise["strengths"] = [str(s) for s in data.get("strengths", [])]
    precise["weaknesses"] = [str(s) for s in data.get("weaknesses", [])]
    precise["malpractice_flags"] = [f for f in data.get("malpractice_flags", []) if isinstance(f, dict)]

    graph = data.get("graph_data") or {}
    radar = graph.get("radar") or {}
    precise["graph_data"] = {
        "radar": {
            "labels": ["Technical", "Communication", "Behavioral", "Problem Solving", "Confidence"],
            "values": [
                precise["technical_score"], precise["communication_score"], precise["behavioral_score"],
                precise["problem_solving_score"], precise["confidence_score"],
            ],
        } if not radar.get("values") else {"labels": radar.get("labels", []), "values": [_clamp(v) for v in radar["values"]]},
        "timeline": [
            {"phase": str(p.get("phase", "")), "duration_pct": _clamp(p.get("duration_pct")), "performance": _clamp(p.get("performance"))}
            for p in graph.get("timeline", []) if isinstance(p, dict)
        ],
        "skill_bars": [
            {"skill": str(b.get("skill", "")), "score": _clamp(b.get("score"))}
            for b in graph.get("skill_bars", []) if isinstance(b, dict)
        ] or [{"skill": s["skill"], "score": s["score"]} for s in precise["skill_assessments"]],
    }
    # Filled in by the Rekognition pass (POST /api/results/{id}/proctoring) when video is available.
    precise["proctoring"] = None
    return precise
