from fastapi import status, HTTPException, Depends
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import APIRouter
from sqlalchemy import select
from db.db_connection import create_db_connection
from auth.jwt_token import get_current_user
from schemas.user_profile_schema import UserProfileFetch
from sql.models.user_model import Users
from sql.models.user_profile_model import UserProfile
from sql.models.user_preferences_model import UserPreferences

router = APIRouter(prefix="/user",
                   tags=["User"])


# gets user profile data
@router.get("/profile")
async def get_user_profile(current_user=Depends(get_current_user), db: AsyncSession = Depends(create_db_connection)):
    """fetch the authenticated user's profile and preferences."""
    user = await db.get(Users, current_user.id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="profile not found")

    profile = await db.scalar(
        select(UserProfile).where(UserProfile.user_id == current_user.id)
    )
    preferences = await db.scalar(
        select(UserPreferences).where(UserPreferences.user_id == current_user.id)
    )

    return {
        "message": "profile data fetched successfully",
        "user_profile_data": {
            "fullname": user.name,
            "email": user.email,
            "travel_style": profile.travel_style if profile else "adventure",
            "budget": profile.budget_preference if profile else "budget",
            "preferences": preferences.travel_interests if preferences else [],
        },
    }


# updates user account details
@router.put("/update-profile")
async def update_user_profile(user: UserProfileFetch, current_user=Depends(get_current_user), db: AsyncSession = Depends(create_db_connection)):
    """save the authenticated user's profile and preferences."""
    try:
        old_user = await db.get(Users, current_user.id)
        if old_user is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="profile not found")

        old_user.name = user.fullname.strip()
        old_user.email = str(user.email)

        profile = await db.scalar(
            select(UserProfile).where(UserProfile.user_id == current_user.id)
        )
        if profile is None:
            profile = UserProfile(
                user_id=current_user.id,
                travel_style=user.travel_style,
                budget_preference=user.budget,
            )
            db.add(profile)
        else:
            profile.travel_style = user.travel_style
            profile.budget_preference = user.budget

        preferences = await db.scalar(
            select(UserPreferences).where(UserPreferences.user_id == current_user.id)
        )
        if preferences is None:
            preferences = UserPreferences(
                user_id=current_user.id,
                travel_interests=user.preferences,
                budget_preference=user.budget,
            )
            db.add(preferences)
        else:
            preferences.travel_interests = user.preferences
            preferences.budget_preference = user.budget

        await db.commit()
        await db.refresh(old_user)
        return {"message": "profile updated successfully"}
    except HTTPException:
        await db.rollback()
        raise
    except Exception as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="failed to update profile",
        ) from exc
