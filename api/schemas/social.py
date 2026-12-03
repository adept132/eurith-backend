from typing import Literal
from uuid import UUID

from pydantic import BaseModel

Relation = Literal["self", "none", "incoming_pending", "outgoing_pending", "friends"]


class SocialProfileCard(BaseModel):
    profile_id: UUID
    nickname: str
    has_avatar: bool
    relation: Relation


class OwnSocialProfile(BaseModel):
    profile: SocialProfileCard | None


class NicknameUpdate(BaseModel):
    nickname: str
