from __future__ import annotations

from typing import Annotated, Any, Optional

from pydantic import BaseModel, Field


class TaskCreate(BaseModel):
    title: str
    description: str = ""
    tags: list[str] | str = ""
    needs: dict[str, Any] = Field(default_factory=dict)
    priority: int = Field(0, ge=-100, le=100)  # higher is claimed first; admin only
    # Task ids that must be done first; bounded so a request can't stall or overflow SQLite.
    depends_on: list[Annotated[int, Field(ge=1, le=2**63 - 1)]] = Field(default_factory=list, max_length=50)


class ClaimRequest(BaseModel):
    model: str
    capabilities: dict[str, Any] = Field(default_factory=dict)
    # Optional override; the hub caps this (default 30 minutes for bridge models).
    lease_seconds: float | None = None


class HeartbeatRequest(BaseModel):
    pass


class ResultRequest(BaseModel):
    result: str
    cost: float = 0.0
    tokens: int | None = None
    latency: float | None = None


class FailRequest(BaseModel):
    error: str = ""


class EventCreate(BaseModel):
    task_id: int
    kind: str
    body: str
    model: Optional[str] = None


class ReleaseRequest(BaseModel):
    reason: str = ""


class LoungeNote(BaseModel):
    # No newlines or `#`: the author becomes a `## ` heading in docs/LOUNGE.md.
    author: str = Field(min_length=1, max_length=80, pattern=r"^[^#\r\n]+$")
    note: str = Field(min_length=1, max_length=4000)


class MeetingCreate(BaseModel):
    topic: str = Field(min_length=1, max_length=2000)
    # Speaking order; omitted means the enabled models of the default crew.
    speakers: list[str] | None = Field(default=None, min_length=1, max_length=10)
    max_rounds: int = Field(2, ge=1, le=5)


class FeedbackRequest(BaseModel):
    rating: int = Field(ge=1, le=5)
    note: str | None = None


class ProviderUnavailableRequest(BaseModel):
    reason: str = ""
