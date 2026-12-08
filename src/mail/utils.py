import hashlib
import hmac
import logging
from typing import Any

from fastapi import HTTPException, status
from itsdangerous import BadData, SignatureExpired, URLSafeTimedSerializer

from src.config import settings


class MailUtils:
    def __init__(self) -> None:
        self.email_serializer = URLSafeTimedSerializer(
            secret_key=settings.email_secret, salt="email-verification"
        )
        self.password_reset_serializer = URLSafeTimedSerializer(
            secret_key=settings.password_reset_secret, salt="password-reset"
        )

    def create_email_verification_token(self, data: dict):
        return self.email_serializer.dumps(data)

    def create_password_reset_token(self, data: dict):
        return self.password_reset_serializer.dumps(data)

    @staticmethod
    def password_fingerprint(hashed_password: str | None) -> str:
        """Changes whenever the password does, which makes reset links single-use."""
        return hmac.new(
            settings.password_reset_secret.encode(),
            (hashed_password or "").encode(),
            hashlib.sha256,
        ).hexdigest()

    @staticmethod
    def decode_url_safe_token(
        token: str,
        serializer: URLSafeTimedSerializer,
        max_age: int = 3600,
        *,
        token_name: str = "email",
        invalid_status: int = status.HTTP_401_UNAUTHORIZED,
        invalid_detail: str = "Could not verify token",
    ) -> dict[str, Any]:
        try:
            token_data = serializer.loads(token, max_age=max_age)
            return token_data
        except SignatureExpired:
            logging.info("Expired %s token", token_name)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="Token has expired"
            )
        except BadData as e:
            logging.warning("Rejected %s token: %s", token_name, type(e).__name__)
            raise HTTPException(
                status_code=invalid_status,
                detail=invalid_detail,
            )


mail_utils = MailUtils()
