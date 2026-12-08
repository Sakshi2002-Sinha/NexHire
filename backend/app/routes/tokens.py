"""Manage personal access tokens for the MCP server.

These routes need a normal login (JWT). An access token can't create or list
tokens, so a leaked token can't be used to mint more.
"""

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.dependencies import get_db
from app.models import User
from app.schemas import ApiTokenCreate, ApiTokenCreated, ApiTokenOut
from app.services import api_tokens

router = APIRouter(prefix="/auth/tokens", tags=["Access tokens"])


@router.post("", response_model=ApiTokenCreated, status_code=status.HTTP_201_CREATED)
def create_token(data: ApiTokenCreate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    token, plaintext = api_tokens.create_token(db, user.id, data.name, data.expires_in_days)
    return ApiTokenCreated(**ApiTokenOut.model_validate(token).model_dump(), token=plaintext)


@router.get("", response_model=list[ApiTokenOut])
def list_tokens(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return api_tokens.list_tokens(db, user.id)


# POST rather than DELETE so the existing CORS policy (GET/POST) covers it.
@router.post("/{token_id}/revoke", status_code=status.HTTP_204_NO_CONTENT)
def revoke_token(token_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    api_tokens.revoke_token(db, user.id, token_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
