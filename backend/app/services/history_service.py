"""Read-only views of a user's interview history and progress.

Shared by the REST routes (the web app) and the MCP tools (AI assistants),
so both always report the same numbers.
"""

from collections import Counter

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import Answer, InterviewSession, Question
from app.schemas import CompetencyScores, DashboardResponse, HistoryResponse, ScorePoint, SessionSummary
from app.services import interview_service as service

TREND_POINTS = 30
TOPIC_ANSWERS = 200


def _round(value) -> float | None:
    return round(float(value), 2) if value is not None else None


def list_sessions(db: Session, user_id: str, limit: int, offset: int = 0, status: str | None = None) -> HistoryResponse:
    """One page of the user's interviews, newest first."""
    base = db.query(InterviewSession).filter(InterviewSession.user_id == user_id)
    if status:
        base = base.filter(InterviewSession.status == status)
    total = base.count()
    sessions = base.order_by(InterviewSession.created_at.desc()).offset(offset).limit(limit).all()
    counts = service.answered_counts(db, [s.id for s in sessions])
    return HistoryResponse(
        total=total,
        sessions=[
            SessionSummary(
                session_id=s.id,
                role=s.role,
                difficulty=s.difficulty,
                status=s.status,
                score=s.total_score,
                questions_answered=counts.get(s.id, 0),
                created_at=s.created_at,
            )
            for s in sessions
        ],
    )


def build_dashboard(db: Session, user_id: str) -> DashboardResponse:
    """Overall progress for one user: totals, trend, competencies and recurring weak topics."""
    scored = (
        InterviewSession.user_id == user_id,
        InterviewSession.status == "completed",
        InterviewSession.total_score.isnot(None),
    )
    total, average, best = (
        db.query(
            func.count(InterviewSession.id),
            func.avg(InterviewSession.total_score),
            func.max(InterviewSession.total_score),
        )
        .filter(*scored)
        .one()
    )
    by_role = (
        db.query(InterviewSession.role, func.avg(InterviewSession.total_score))
        .filter(*scored)
        .group_by(InterviewSession.role)
        .all()
    )
    recent = (
        db.query(InterviewSession)
        .filter(*scored)
        .order_by(func.coalesce(InterviewSession.completed_at, InterviewSession.created_at).desc())
        .limit(TREND_POINTS)
        .all()
    )
    # Averaged from answers so sessions finished before the summary columns existed still count.
    answer_scope = (
        db.query(Answer)
        .join(Question, Answer.question_id == Question.id)
        .join(InterviewSession, Question.session_id == InterviewSession.id)
        .filter(*scored)
    )
    comm, tech, prob, conf = answer_scope.with_entities(
        func.avg(Answer.communication_score),
        func.avg(Answer.technical_depth_score),
        func.avg(Answer.problem_solving_score),
        func.avg(Answer.confidence_score),
    ).one()
    topic_rows = (
        answer_scope.order_by(Answer.created_at.desc()).limit(TOPIC_ANSWERS).with_entities(Answer.weak_topics).all()
    )
    topics = Counter(topic for (row,) in topic_rows for topic in (row or []))

    return DashboardResponse(
        total_interviews=total,
        average_score=_round(average),
        best_score=_round(best),
        avg_score_by_role={role: _round(score) for role, score in by_role},
        score_over_time=[
            ScorePoint(date=s.completed_at or s.created_at, score=s.total_score, role=s.role) for s in reversed(recent)
        ],
        competencies=CompetencyScores(
            communication=_round(comm),
            technical_depth=_round(tech),
            problem_solving=_round(prob),
            confidence=_round(conf),
        ),
        weak_topics=[topic for topic, _ in topics.most_common(6)],
    )
