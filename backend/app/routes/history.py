from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.dependencies import get_db
from app.models import User
from app.schemas import HistoryResponse, InterviewDetailResponse
from app.services import interview_service as service
from app.services.history_service import list_sessions

router = APIRouter(prefix="/history", tags=["History"])


@router.get("", response_model=HistoryResponse)
def get_history(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return list_sessions(db, user.id, limit, offset)


@router.get("/{session_id}", response_model=InterviewDetailResponse)
def get_session_detail(session_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return service.session_detail(db, user, session_id)
