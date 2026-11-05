"""Device-channel access for the official app, not private EAS transport."""
import os

from api.services.models import AppUser

# Confirmed owner account. UID is an identifier, not a credential. Keep this
# server-side: neither an email supplied by the client nor a hidden menu grants access.
_DEFAULT_ALLOWED_UIDS = "hrwxtskkXEXHmAvc0p6aiV0Iqm63"


def preview_allowed(user: AppUser) -> bool:
    configured = os.environ.get("PREVIEW_UPDATES_ALLOWED_UIDS", _DEFAULT_ALLOWED_UIDS)
    allowed_uids = {uid.strip() for uid in configured.split(",") if uid.strip()}
    return bool(
        user.is_active
        and user.deletion_requested_at is None
        and user.firebase_uid
        and user.firebase_uid in allowed_uids
    )
