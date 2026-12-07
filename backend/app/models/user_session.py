import uuid
from datetime import datetime

from sqlalchemy import Column, DateTime
from sqlmodel import Field

from app.models.base import BaseTable


class UserSession(BaseTable, table=True):
    """一次登入的 session（ADR-0037）：登出就刪掉這一列，複製走的 cookie 隨即失效。

    只存憑證的 SHA-256（憑證是高熵隨機字串，不需要慢雜湊）；明文只在使用者的 cookie 裡。
    """

    __tablename__ = "user_session"  # pyright: ignore[reportAssignmentType]

    user_id: uuid.UUID = Field(foreign_key="user.id", ondelete="CASCADE", index=True)
    token_hash: str = Field(unique=True, description="憑證的 SHA-256（十六進位）")
    expires_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False, index=True)
    )
