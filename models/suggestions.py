from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, Integer, String, Text

from models.palettes import Base


class YarnBrandSuggestion(Base):
    __tablename__ = "yarn_brand_suggestions"

    id = Column(Integer, primary_key=True, index=True)
    brand_name = Column(String(120), nullable=False)
    website = Column(String(255), nullable=True)
    notes = Column(Text, nullable=True)
    submitted_by = Column(String(255), nullable=True)
    status = Column(String(32), nullable=False, default="pending")
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
