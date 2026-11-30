from fastapi import Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from firebase_admin import auth, exceptions

from api.core.firebase_admin import verify_firebase_token

from collections.abc import AsyncGenerator
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import SessionLocal  # поправишь под свой путь

async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with SessionLocal() as session:
        yield session

firebase_bearer_scheme = HTTPBearer()

async def firebase_auth_call(function, *args):
    try:
        return await run_in_threadpool(function, *args)
    except auth.UserNotFoundError as error:
        raise HTTPException(401, {"code": "account_deleted"}) from error
    except auth.RevokedIdTokenError as error:
        raise HTTPException(401, {"code": "session_revoked"}) from error
    except auth.UserDisabledError as error:
        raise HTTPException(401, {"code": "account_disabled"}) from error
    except (auth.InvalidIdTokenError, ValueError) as error:
        raise HTTPException(401, {"code": "invalid_id_token"}) from error
    except exceptions.FirebaseError as error:
        raise HTTPException(503, {"code": "firebase_auth_unavailable"}) from error


async def get_current_firebase_claims(
    credentials: HTTPAuthorizationCredentials = Depends(firebase_bearer_scheme),
) -> dict:
    return await firebase_auth_call(verify_firebase_token, credentials.credentials)
