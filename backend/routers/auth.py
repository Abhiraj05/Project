import secrets

from fastapi import status, HTTPException, Depends
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import APIRouter
from sqlalchemy import select
from db.db_connection import create_db_connection
from cache.redis_client import get_redis_client
from auth.hash_password import hash_password, verify_password
from auth.jwt_token import create_token, get_current_user
from schemas.user_schema import UserSchema
from schemas.user_login_schema import UserLoginSchema
from schemas.reset_mail_schema import ResetMailSchema
from schemas.verify_otp_schema import VerifyOtpSchema
from schemas.set_new_password_schema import SetNewPasswordSchema
from services.otp_generation import (
    generate_otp,
    otp_key,
    password_reset_token_key,
)
from services.email_service import create_mail, registration_successful_body, password_reset_otp_body, password_reset_successful_body
from sql.models.user_model import Users
from sql.models.user_profile_model import UserProfile
from sql.models.user_preferences_model import UserPreferences
from schemas.user_profile_schema import UserProfileFetch

router = APIRouter(prefix="/auth",
                   tags=["Authentication"])


def _profile_name(value: str) -> str:
    """Normalize a profile value for consistent persistence."""
    return value.strip().lower().replace("_", "-")


@router.get("/get-profile")
async def get_profile(
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(create_db_connection),
):
    """fetch the authenticated user's profile and preferences."""
    user = await db.get(Users, current_user.id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="profile not found",
        )

    profile = await db.scalar(
        select(UserProfile).where(UserProfile.user_id == current_user.id)
    )
    preferences = await db.scalar(
        select(UserPreferences).where(UserPreferences.user_id == current_user.id)
    )

    return {
        "user": {
            "fullname": user.name,
            "email": user.email,
            "travel_style": profile.travel_style if profile else "adventure",
            "budget": profile.budget_preference if profile else "budget",
            "preferences": preferences.travel_interests if preferences else [],
        }
    }


@router.put("/update-profile")
async def update_profile(
    profile_data: UserProfileFetch,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(create_db_connection),
):
    """save the authenticated user's profile and preferences."""
    user = await db.get(Users, current_user.id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="profile not found",
        )

    try:
        profile_data.fullname = profile_data.fullname.strip()
        user.name = profile_data.fullname
        user.email = str(profile_data.email)

        profile = await db.scalar(
            select(UserProfile).where(UserProfile.user_id == current_user.id)
        )
        if profile is None:
            profile = UserProfile(
                user_id=current_user.id,
                travel_style=_profile_name(profile_data.travel_style),
                budget_preference=_profile_name(profile_data.budget),
            )
            db.add(profile)
        else:
            profile.travel_style = _profile_name(profile_data.travel_style)
            profile.budget_preference = _profile_name(profile_data.budget)

        preferences = await db.scalar(
            select(UserPreferences).where(UserPreferences.user_id == current_user.id)
        )
        if preferences is None:
            preferences = UserPreferences(
                user_id=current_user.id,
                travel_interests=profile_data.preferences,
                budget_preference=_profile_name(profile_data.budget),
            )
            db.add(preferences)
        else:
            preferences.travel_interests = profile_data.preferences
            preferences.budget_preference = _profile_name(profile_data.budget)

        await db.commit()
        await db.refresh(user)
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


@router.delete("/delete-account")
async def delete_account(
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(create_db_connection),
):
    """remove the authenticated user's account."""
    user = await db.get(Users, current_user.id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="profile not found",
        )

    try:
        await db.delete(user)
        await db.commit()
        return {"message": "account deleted successfully"}
    except Exception as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="failed to delete account",
        ) from exc

# checks whether new or older user & then register's user
@router.post("/signup")
async def create_user(user: UserSchema, db: AsyncSession = Depends(create_db_connection)):
    """register a user and return an access token."""
    try:
        existing_user = await db.scalar(select(Users).where(Users.email == user.email))
        if existing_user is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="user already exists",
            )

        new_user = Users(
            name=user.name,
            email=user.email,
            phone_no=user.phone_no,
            gender=user.gender,
            password_hash=hash_password(user.password),
        )
        db.add(new_user)
        await db.commit()
        await db.refresh(new_user)

        await create_mail(
            "Registration Successful",
            user.email,
            registration_successful_body(user.name),
        )
        return {
            "message": "registered successfully",
            "access_token": create_token({"sub": new_user.email}),
        }
    except HTTPException:
        await db.rollback()
        raise
    except Exception as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="registration failed",
        ) from exc


# checks credentials & login's the user
@router.post("/signin")
async def login(user: UserLoginSchema, db: AsyncSession = Depends(create_db_connection)):
    """authenticate a user and return an access token."""
    try:
        account = await db.scalar(select(Users).where(Users.email == user.email))
        if account is None or not verify_password(user.password, account.password_hash):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid credentials",
            )
        return {
            "message": "login successfully",
            "access_token": create_token({"sub": account.email}),
            "user_name": account.name,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="login failed",
        ) from exc


# sends reset password mail to user
@router.post("/reset-password")
async def reset_password(email: ResetMailSchema, db: AsyncSession = Depends(create_db_connection)):
    """send a password-reset verification code."""
    user_email = email.user_email.strip().lower()
    account = await db.scalar(select(Users).where(Users.email == user_email))
    if account is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="profile not found",
        )

    otp = generate_otp()
    await get_redis_client().set(otp_key(user_email), otp, ex=300)
    await create_mail(
        "Reset Your Password",
        user_email,
        password_reset_otp_body(account.name, int(otp)),
    )
    return {"message": "reset password mail sent successfully"}


@router.post("/resend-otp")
async def resend_otp(email: ResetMailSchema, db: AsyncSession = Depends(create_db_connection)):
    """send a replacement password-reset code."""
    user_email = email.user_email.strip().lower()
    account = await db.scalar(select(Users).where(Users.email == user_email))
    if account is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="profile not found",
        )

    otp = generate_otp()
    await get_redis_client().set(otp_key(user_email), otp, ex=300)
    await create_mail(
        "Reset Your Password",
        user_email,
        password_reset_otp_body(account.name, int(otp)),
    )
    return {"message": "a new verification code has been sent"}


# verify otp entered by user
@router.post("/verify-otp")
async def verify_otp(data: VerifyOtpSchema):
    """verify a code and issue a short-lived reset token."""
    user_email = data.user_email.strip().lower()
    redis = get_redis_client()
    stored_otp = await redis.get(otp_key(user_email))
    if stored_otp is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="otp not found or expired",
        )
    if data.otp != int(stored_otp):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="invalid otp",
        )

    await redis.delete(otp_key(user_email))
    reset_token = secrets.token_urlsafe(32)
    await redis.set(password_reset_token_key(reset_token), user_email, ex=300)
    return {
        "message": "otp verified successfully",
        "reset_token": reset_token,
    }


# update password of the user
@router.post("/update-password")
async def update_password(data: SetNewPasswordSchema, db: AsyncSession = Depends(create_db_connection)):
    """set a password using its verified reset token."""
    redis = get_redis_client()
    token_key = password_reset_token_key(data.reset_token)
    user_email = await redis.get(token_key)
    if user_email is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="password reset token is invalid or expired",
        )
    if isinstance(user_email, bytes):
        user_email = user_email.decode("utf-8")

    account = await db.scalar(select(Users).where(Users.email == user_email))
    if account is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="profile not found",
        )
    try:
        account.password_hash = hash_password(data.user_password)
        await db.commit()
        await db.refresh(account)
        await redis.delete(token_key)
        await create_mail(
            "Password Reset Successful",
            account.email,
            password_reset_successful_body(account.name, account.email),
        )
        return {"message": "password updated successfully"}
    except Exception as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="failed to update password",
        ) from exc
