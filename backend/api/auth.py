import logging
from datetime import datetime, timedelta
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from jose import jwt, JWTError
import httpx
from sqlalchemy.future import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database.db import get_db_session
from backend.models.db_models import User
from backend.utils.config import settings
from backend.utils.crypto import token_crypto

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

router = APIRouter(prefix="/api/auth", tags=["auth"])

GOOGLE_OAUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile"
]


def create_session_token(user_id: str, email: str) -> str:
    """Helper to generate our custom app-level JWT session token."""
    expire = datetime.utcnow() + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode = {
        "sub": str(user_id),
        "email": email,
        "exp": expire
    }
    encoded_jwt = jwt.encode(to_encode, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
    return encoded_jwt


async def get_current_user_id(request: Request) -> str:
    """Dependency to extract user ID from the secure HTTP-only cookie."""
    token = request.cookies.get("session_token")
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated - Missing session cookie"
        )
    try:
        payload = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
        user_id = payload.get("sub")
        if not user_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Not authenticated - Invalid session token"
            )
        return user_id
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated - Invalid or expired session token"
        )


@router.get("/google/login")
async def google_login():
    """
    Step 1: Redirect the user to Google's OAuth 2.0 server.
    We pass prompt=consent and access_type=offline to guarantee Google returns a refresh token.
    """
    params = {
        "client_id": settings.GOOGLE_CLIENT_ID,
        "redirect_uri": settings.GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent"  # Forces consent screen to ensure refresh token is always returned
    }
    query_string = "&".join(f"{k}={httpx.URL(v)}" if isinstance(v, str) else f"{k}={v}" for k, v in params.items())
    authorization_url = f"{GOOGLE_OAUTH_URL}?{query_string}"
    return RedirectResponse(url=authorization_url)


@router.get("/google/callback")
async def google_callback(response: Response, code: Optional[str] = None, error: Optional[str] = None):
    """
    Step 2: Google redirects back here with an authorization code.
    We exchange this code for tokens, fetch the user info, upsert the user record, and set the session cookie.
    """
    try:
        logger.info("Google OAuth callback endpoint hit.")
        if error:
            logger.error(f"Google OAuth callback error from query param: {error}")
            # Redirect back to frontend landing with the error code
            return RedirectResponse(url=f"{settings.FRONTEND_URL}/?error={error}")
        
        if not code:
            logger.error("Google OAuth callback missing required auth 'code' parameter.")
            raise HTTPException(status_code=400, detail="Missing authorization code")

        # Exchange authorization code for tokens
        logger.info("Exchanging auth code for tokens with Google API...")
        async with httpx.AsyncClient() as client:
            token_response = await client.post(
                GOOGLE_TOKEN_URL,
                data={
                    "client_id": settings.GOOGLE_CLIENT_ID,
                    "client_secret": settings.GOOGLE_CLIENT_SECRET,
                    "code": code,
                    "redirect_uri": settings.GOOGLE_REDIRECT_URI,
                    "grant_type": "authorization_code"
                }
            )
            
        if token_response.status_code != 200:
            logger.error(f"Google Token exchange failed with status={token_response.status_code}. Response: {token_response.text}")
            return RedirectResponse(
                url=f"{settings.FRONTEND_URL}/?error=token_exchange_failed"
            )
        
        token_data = token_response.json()
        access_token = token_data.get("access_token")
        refresh_token = token_data.get("refresh_token")
        logger.info(f"Successfully exchanged tokens. Has refresh token: {refresh_token is not None}")
        
        # Retrieve user information using access token
        logger.info("Retrieving user identity info from Google API...")
        async with httpx.AsyncClient() as client:
            userinfo_response = await client.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"}
            )
            
        if userinfo_response.status_code != 200:
            logger.error(f"Retrieving Google user info failed with status={userinfo_response.status_code}. Response: {userinfo_response.text}")
            return RedirectResponse(
                url=f"{settings.FRONTEND_URL}/?error=failed_fetching_user_info"
            )
            
        user_info = userinfo_response.json()
        google_id = user_info.get("id")
        email = user_info.get("email")
        name = user_info.get("name")
        
        if not google_id or not email:
            logger.error(f"Incomplete user info fields from Google profile: google_id={google_id}, email={email}")
            return RedirectResponse(
                url=f"{settings.FRONTEND_URL}/?error=incomplete_user_data"
            )

        # Upsert user record in Database
        logger.info(f"Upserting user: email={email}, google_id={google_id}")
        try:
            async with get_db_session() as session:
                query = select(User).where(User.google_id == google_id)
                result = await session.execute(query)
                db_user = result.scalar_one_or_none()
                
                # Encrypt the refresh token if received
                refresh_token_encrypted = None
                if refresh_token:
                    try:
                        refresh_token_encrypted = token_crypto.encrypt(refresh_token)
                        logger.info("New OAuth refresh token received and encrypted successfully.")
                    except Exception as encrypt_err:
                        logger.error(f"Failed to encrypt refresh token: {encrypt_err}")
                        return RedirectResponse(
                            url=f"{settings.FRONTEND_URL}/?error=encryption_failed"
                        )
                
                if db_user:
                    logger.info(f"Existing user found with id={db_user.id}. Updating email and name fields.")
                    db_user.email = email
                    db_user.name = name
                    if refresh_token_encrypted:
                        db_user.refresh_token_encrypted = refresh_token_encrypted
                else:
                    logger.info("No matching user found. Creating new User record.")
                    db_user = User(
                        google_id=google_id,
                        email=email,
                        name=name,
                        refresh_token_encrypted=refresh_token_encrypted
                    )
                    session.add(db_user)
                    
                await session.flush()  # Make sure db_user gets its ID assigned
                user_uuid = db_user.id
                user_email = db_user.email
                logger.info(f"User DB record flushed. user_id={user_uuid}, email={user_email}")
        except Exception as db_err:
            logger.error(f"Database error during user upsert: {db_err}", exc_info=True)
            return RedirectResponse(
                url=f"{settings.FRONTEND_URL}/?error=database_error"
            )

        # Generate custom JWT session token
        session_token = create_session_token(str(user_uuid), user_email)
        logger.info("Generated app-level JWT session token successfully.")

        # Prepare redirect response to the dashboard
        dashboard_url = f"{settings.FRONTEND_URL}/dashboard"
        redirect_resp = RedirectResponse(url=dashboard_url)
        
        # Set the session token in an HTTP-only secure cookie
        is_secure = settings.FRONTEND_URL.startswith("https")
        redirect_resp.set_cookie(
            key="session_token",
            value=session_token,
            httponly=True,
            secure=is_secure,
            samesite="lax",
            path="/",
            max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
        )
        logger.info("Session cookie successfully configured. Redirecting browser to dashboard.")
        
        return redirect_resp
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        logger.error(f"DIAGNOSTIC TRACEBACK DETECTED: {tb}")
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=500, content={"error": str(e), "traceback": tb})


@router.get("/me")
async def get_me(user_id: str = Depends(get_current_user_id)):
    """
    Returns user details for the active session.
    Since RLS is enabled, we fetch the user record using the get_db_session context manager
    populated with user_id, which restricts access appropriately.
    """
    async with get_db_session(user_id=user_id) as session:
        query = select(User).where(User.id == user_id)
        result = await session.execute(query)
        db_user = result.scalar_one_or_none()
        
        if not db_user:
            raise HTTPException(status_code=404, detail="User not found")
            
        return {
            "id": str(db_user.id),
            "email": db_user.email,
            "name": db_user.name,
            "created_at": db_user.created_at
        }


@router.post("/logout")
async def logout(response: Response):
    """Logs the user out by clearing the HTTP-only session cookie."""
    response.delete_cookie(
        key="session_token",
        path="/",
        httponly=True,
        # To clear a cookie, SameSite/Secure should align with how it was set
        samesite="lax"
    )
    return {"status": "success", "message": "Successfully logged out"}
