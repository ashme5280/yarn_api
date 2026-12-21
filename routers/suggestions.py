from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.orm import Session

from deps import SessionLocal, get_user_tier, is_actual_admin_request, require_admin
from models.suggestions import YarnBrandSuggestion
from schemas import (
    YarnBrandSuggestionCreate,
    YarnBrandSuggestionOut,
    YarnBrandSuggestionStatusUpdate,
)

router = APIRouter()


def create_yarn_brand_suggestion_record(
    db: Session,
    payload: YarnBrandSuggestionCreate,
    submitted_by: str | None,
) -> dict:
    suggestion = YarnBrandSuggestion(
        brand_name=payload.brand_name,
        website=payload.website,
        notes=payload.notes,
        submitted_by=submitted_by,
    )
    db.add(suggestion)
    db.commit()
    db.refresh(suggestion)
    return {
        "id": suggestion.id,
        "message": "Thanks! Your yarn brand suggestion has been submitted.",
    }


@router.post("/api/suggestions/yarn-brand", status_code=status.HTTP_201_CREATED)
def suggest_yarn_brand(
    payload: YarnBrandSuggestionCreate,
    request: Request,
    x_admin_token: str | None = Header(default=None),
):
    tier = get_user_tier(request, x_admin_token)
    if tier not in ("member", "admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Member or admin access required.",
        )

    submitted_by = (
        request.session.get("member_email")
        or request.session.get("shopify_email")
        or ("admin" if is_actual_admin_request(request, x_admin_token) else None)
    )

    with SessionLocal() as db:
        return create_yarn_brand_suggestion_record(db, payload, submitted_by)


@router.get(
    "/api/admin/suggestions/yarn-brand",
    response_model=list[YarnBrandSuggestionOut],
)
def list_yarn_brand_suggestions(_admin=Depends(require_admin)):
    with SessionLocal() as db:
        return (
            db.query(YarnBrandSuggestion)
            .order_by(YarnBrandSuggestion.created_at.desc())
            .all()
        )


@router.patch(
    "/api/admin/suggestions/yarn-brand/{suggestion_id}",
    response_model=YarnBrandSuggestionOut,
)
def update_yarn_brand_suggestion_status(
    suggestion_id: int,
    payload: YarnBrandSuggestionStatusUpdate,
    _admin=Depends(require_admin),
):
    with SessionLocal() as db:
        row = (
            db.query(YarnBrandSuggestion)
            .filter(YarnBrandSuggestion.id == suggestion_id)
            .first()
        )
        if not row:
            raise HTTPException(status_code=404, detail="Suggestion not found.")
        row.status = payload.status
        db.commit()
        db.refresh(row)
        return row
