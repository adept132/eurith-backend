import os
import json

import firebase_admin
from firebase_admin import auth, credentials

# Локальный путь оставляем для разработки на твоем компе
LOCAL_SERVICE_ACCOUNT_PATH = "api/firebase/fitpilot-6b389-firebase-adminsdk-fbsvc-12056c2e01.json"

if not firebase_admin._apps:
    # 1. Пытаемся достать JSON прямо из переменной окружения (сработает на Render)
    firebase_creds_str = os.getenv("FIREBASE_CREDENTIALS")

    if firebase_creds_str:
        # Парсим строку в словарь и отдаем Firebase
        creds_dict = json.loads(firebase_creds_str)
        cred = credentials.Certificate(creds_dict)
    else:
        # 2. Если переменной нет, читаем из файла (сработает у тебя локально)
        cred = credentials.Certificate(LOCAL_SERVICE_ACCOUNT_PATH)

    firebase_admin.initialize_app(cred)


def verify_firebase_token(id_token: str) -> dict:
    claims = auth.verify_id_token(id_token)
    check_firebase_account(claims)
    return claims


def check_firebase_account(claims: dict) -> None:
    """Check the underlying sign-in against Firebase's revocation timestamp."""
    authenticated_at = claims.get("auth_time")
    if type(authenticated_at) is not int:
        raise auth.InvalidIdTokenError("Firebase ID token is missing auth_time")
    user = auth.get_user(claims["uid"])
    if user.disabled:
        raise auth.UserDisabledError("The Firebase account is disabled")
    valid_after = user.tokens_valid_after_timestamp // 1000
    created = (user.user_metadata.creation_timestamp or 0) // 1000
    # Firebase may initialize validSince to the account creation second.
    # Once advanced, also reject sessions started in the revocation second.
    if authenticated_at < valid_after or (authenticated_at == valid_after and valid_after > created):
        raise auth.RevokedIdTokenError("The Firebase session has been revoked")
