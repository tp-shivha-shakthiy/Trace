"""Authenticated current-user endpoints (the owner's full profile).

``GET /api/v1/me``            - the authenticated user's identity
``GET /api/v1/me/profile``    - the owner's complete profile, including
                                private repositories and private-derived
                                intelligence
``GET /api/v1/me/assessments/backend`` - the owner's Backend/API engineering
                                evidence assessment (M2.1), from their own
                                deep-sync records only
``GET /api/v1/me/assessments/ml`` - the owner's Applied ML evidence assessment
                                (M2.9, experimental), from the same records

All require a valid application session (the HttpOnly cookie issued at
GitHub OAuth success). Ownership is derived from the session, never from
client-supplied developer ids or usernames.
"""

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.deps import get_current_developer, get_db
from app.models import Developer
from app.schemas import (
    BackendAssessmentResponse,
    DeveloperProfileResponse,
    MeResponse,
    MlAssessmentResponse,
    MlCodeAssessmentResponse,
)
from app.services import profiles
from app.services.backend_assessment import build_backend_assessment
from app.services.ml_assessment import build_ml_assessment
from app.services.ml_code_assessment import build_ml_code_assessment
from app.services.sync_coverage import IngestionLimits

router = APIRouter(tags=["me"])


@router.get("/me", response_model=MeResponse)
async def me(
    current: Developer = Depends(get_current_developer),
) -> MeResponse:
    """Return the authenticated TRACE user's identity."""
    return MeResponse(
        username=current.username,
        name=current.name,
        avatar_url=current.avatar_url,
        html_url=current.html_url,
    )


@router.get(
    "/me/profile",
    response_model=DeveloperProfileResponse,
)
async def my_profile(
    request: Request,
    current: Developer = Depends(get_current_developer),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Return the authenticated owner's full profile (public + private)."""
    return await profiles.get_my_profile(
        db,
        current,
        limits=IngestionLimits.from_settings(request.app.state.settings),
    )


@router.get(
    "/me/assessments/backend",
    response_model=BackendAssessmentResponse,
)
async def my_backend_assessment(
    request: Request,
    current: Developer = Depends(get_current_developer),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Return the owner's Backend/API evidence assessment.

    Deep-sync records exist only in the signed-in developer's own partition,
    so there is no variant for other or fetched developers.
    """
    return await build_backend_assessment(
        db,
        current,
        history_days=request.app.state.settings.deep_history_days,
    )


@router.get(
    "/me/assessments/ml",
    response_model=MlCodeAssessmentResponse | MlAssessmentResponse,
)
async def my_ml_assessment(
    request: Request,
    current: Developer = Depends(get_current_developer),
    db: AsyncSession = Depends(get_db),
) -> MlAssessmentResponse:
    """Return stored metadata that suggests Applied ML work (experimental).

    File names, manifests and commit messages are compared; code is never read,
    so nothing here is verified. Not for comparing, ranking or summarising
    developers.

    Owner only, like the backend assessment. Commit messages are used to decide
    what counts; only the matched terms are returned, never the message.

    With ``CODE_SIGNALS_ENABLED``, what the code scanner stored is evidence too,
    and the response has the additional fields.
    """
    settings = request.app.state.settings
    if settings.code_signals_enabled:
        return MlCodeAssessmentResponse.model_validate(
            await build_ml_code_assessment(
                db, current, history_days=settings.deep_history_days
            )
        )
    return MlAssessmentResponse.model_validate(
        await build_ml_assessment(db, current, history_days=settings.deep_history_days)
    )
