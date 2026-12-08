import hmac
import uuid
from datetime import datetime, timedelta, timezone

from authlib.integrations.starlette_client import OAuthError
from fastapi import HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.core.redis import sign_in_codes, token_blocklist
from src.mail.utils import mail_utils
from src.users.models import User
from src.users.schemas import GoogleUser
from src.users.service import UserService, oauth_service

from .schemas import PasswordResetConfirm, Token
from .utils import (
    ACCESS_TOKEN_EXPIRY,
    REFRESH_TOKEN_EXPIRY_DAYS,
    challenge_for,
    create_access_token,
    decode_token,
    hash_password,
    oauth,
    verify_password,
)

service = UserService()


class AuthService:
    def _build_token_payload(self, user: User) -> dict:
        return {"email": user.email, "user_id": str(user.id)}

    def generate_token_pair(self, user: User) -> Token:
        return self._create_token_pair(
            self._build_token_payload(user), session_id=str(uuid.uuid4())
        )

    def _create_token_pair(self, payload: dict, session_id: str) -> Token:
        access_token = create_access_token(
            payload,
            expiry=timedelta(seconds=ACCESS_TOKEN_EXPIRY),
            refresh=False,
            session_id=session_id,
        )
        refresh_token = create_access_token(
            payload,
            expiry=timedelta(days=REFRESH_TOKEN_EXPIRY_DAYS),
            refresh=True,
            session_id=session_id,
        )
        return Token(access_token=access_token, refresh_token=refresh_token)

    async def _ensure_not_revoked(self, payload: dict) -> None:
        jti = payload.get("jti")
        if not jti:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token payload",
            )

        # Tokens issued before sessions existed have no sid.
        sid = payload.get("sid")
        if await token_blocklist.token_in_blocklist(jti) or (
            sid and await token_blocklist.session_in_blocklist(sid)
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token has been revoked",
            )

    async def authenticate_user(
        self, email: str, password: str, session: AsyncSession
    ) -> User:
        user = await service._get_user_by_email(email, session)
        # Accounts that sign in with Google have no password.
        if (
            user is None
            or user.hashed_password is None
            or not verify_password(password, user.hashed_password)
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password",
            )

        return user

    async def refresh_tokens(self, refresh_token: str) -> Token:
        payload = decode_token(refresh_token)

        if payload is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired token",
            )

        if not payload.get("refresh", False):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Refresh token required",
            )

        await self._ensure_not_revoked(payload)

        user_data = payload.get("user") or {}
        email = user_data.get("email")
        user_id = user_data.get("user_id")

        if not email or not user_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token payload",
            )

        remaining_ttl = max(
            1, int(payload["exp"] - datetime.now(timezone.utc).timestamp())
        )
        await token_blocklist.add_token_to_blocklist(
            payload["jti"], expiry=remaining_ttl
        )

        new_payload = {"email": email, "user_id": user_id}

        return self._create_token_pair(
            new_payload, session_id=payload.get("sid") or str(uuid.uuid4())
        )

    async def revoke_token(self, token: str) -> dict:
        # An expired access token must still be able to end its session.
        payload = decode_token(token, allow_expired=True)
        if payload is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired token",
            )
        jti = payload.get("jti")
        if jti:
            token_expiry = max(
                1, int(payload["exp"] - datetime.now(timezone.utc).timestamp())
            )
            await token_blocklist.add_token_to_blocklist(jti, token_expiry)
        sid = payload.get("sid")
        if sid:
            # Outlives every refresh token in the session, with a little slack.
            lifetime = timedelta(days=REFRESH_TOKEN_EXPIRY_DAYS, minutes=1)
            await token_blocklist.add_session_to_blocklist(
                sid, expiry=int(lifetime.total_seconds())
            )
        return {"message": "logged out"}

    async def get_current_user(self, token: str, session: AsyncSession) -> User:
        payload = decode_token(token)

        if payload is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired token",
            )
        if payload.get("refresh", False):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Access token required",
            )

        await self._ensure_not_revoked(payload)

        user_data = payload.get("user") or {}
        email = user_data.get("email")

        if not email:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token payload",
            )

        user = await service.get_user_by_email(email, session)
        # The id too, since an email can move to a new account: see _take_over.
        if user is None or str(user.id) != user_data.get("user_id"):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="User not found",
            )

        return user

    async def oauth_callback(self, request: Request, session: AsyncSession):
        try:
            token = await oauth.google.authorize_access_token(request)  # type: ignore
        except OAuthError as e:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Google authentication failed: {str(e)}",
            )

        userinfo = token.get("userinfo")
        if not userinfo:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Could not retrieve user info from Google",
            )

        challenge = request.session.pop("sign_in_challenge", None)
        if not challenge:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Please start signing in again",
            )

        google_user = GoogleUser(**userinfo)
        user = await oauth_service.handler_google_user(google_user, session)
        # get_session commits after the response is sent, which could be too late:
        # the browser comes straight back with the code, and the user must exist.
        await session.commit()

        # Tokens never go in the URL: anyone could send someone else a link
        # containing theirs. The code only works with the browser's verifier.
        code = await sign_in_codes.create(user.email, challenge)
        return RedirectResponse(
            url=f"{settings.frontend_url}/auth/callback?code={code}"
        )

    async def redeem_sign_in_code(
        self, code: str, verifier: str, session: AsyncSession
    ) -> User:
        invalid = HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This sign-in link is invalid or has expired",
        )
        sign_in = await sign_in_codes.redeem(code)
        if sign_in is None or not hmac.compare_digest(
            challenge_for(verifier), sign_in["challenge"]
        ):
            raise invalid

        user = await service.get_user_by_email(sign_in["email"], session)
        if user is None:
            raise invalid
        return user

    async def verify_user_account(self, token: str, session: AsyncSession):
        token_data = mail_utils.decode_url_safe_token(
            token,
            mail_utils.email_serializer,
            token_name="verification",
            invalid_status=status.HTTP_400_BAD_REQUEST,
            invalid_detail="Invalid or expired verification link",
        )
        email = token_data.get("email")
        if not email:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid verification token",
            )

        user = await service.get_user_by_email(email, session)
        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="User not found"
            )
        if user.is_verified:
            return RedirectResponse(
                url=f"{settings.frontend_url}/login?verified=already"
            )

        await service._verify_user(user, session)
        return RedirectResponse(url=f"{settings.frontend_url}/login?verified=true")

    async def password_reset(
        self, token: str, password: PasswordResetConfirm, session: AsyncSession
    ):
        token_data = mail_utils.decode_url_safe_token(
            token,
            mail_utils.password_reset_serializer,
            token_name="password-reset",
        )
        if token_data.get("type") != "password-reset":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid password reset token",
            )
        email = token_data.get("email")
        if not email:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid password reset token",
            )
        user = await service.get_user_by_email(email, session)

        if not user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Could not veirfy user"
            )

        link_used = HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Reset link is invalid or has already been used",
        )
        if token_data.get("pwd") != mail_utils.password_fingerprint(
            user.hashed_password
        ):
            raise link_used

        if password.new_password != password.confirm_new_password:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Passwords do not match"
            )
        password_hash = hash_password(password.new_password)
        if not await service._reset_password(user, password_hash, session):
            raise link_used
        return ({"message": "Password reset successful"},)


auth_service = AuthService()
