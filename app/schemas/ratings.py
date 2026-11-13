from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field


class ReviewReplyUpdate(BaseModel):
    reply: str = Field(min_length=1, max_length=1200)


class RatingTrendPoint(BaseModel):
    period: str
    gym_rating: float = 0
    trainer_rating: float = 0
    review_count: int = 0


class TrainerRatingPerformance(BaseModel):
    trainer_id: UUID
    trainer_name: str
    average_rating: float = 0
    total_reviews: int = 0


class ManagedReview(BaseModel):
    id: UUID
    review_type: Literal["gym", "trainer"]
    member_id: UUID
    member_name: str
    trainer_id: UUID | None = None
    trainer_name: str | None = None
    review_month: date
    rating: int
    feedback: str | None = None
    owner_reply: str | None = None
    replied_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class RatingsDashboard(BaseModel):
    gym_average_rating: float = 0
    gym_total_reviews: int = 0
    combined_average_rating: float = 0
    total_reviews: int = 0
    response_rate: float = 0
    gym_distribution: dict[int, int] = Field(default_factory=lambda: {star: 0 for star in range(1, 6)})
    trends: list[RatingTrendPoint] = Field(default_factory=list)
    trainers: list[TrainerRatingPerformance] = Field(default_factory=list)
    reviews: list[ManagedReview] = Field(default_factory=list)
