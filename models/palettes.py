from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)

# Replace this with wherever your SQLAlchemy declarative Base lives (e.g. from db import Base)
from import_yarns import Base


class PaletteTag(Base):
    __tablename__ = "palette_tags"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(60), unique=True, nullable=False, index=True)
    is_curated = Column(Boolean, default=False, nullable=False)


class SharedPalette(Base):
    __tablename__ = "shared_palettes"

    id = Column(Integer, primary_key=True, index=True)
    share_slug = Column(String(64), unique=True, nullable=False, index=True)
    title = Column(String(140), nullable=False)
    description = Column(Text, nullable=True)
    creator_email = Column(String(255), nullable=False, index=True)
    creator_display_name = Column(String(140), nullable=True)
    is_public_gallery = Column(Boolean, default=False, nullable=False, index=True)
    is_hidden = Column(Boolean, default=False, nullable=False, index=True)
    is_anonymous = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class SharedPaletteItem(Base):
    __tablename__ = "shared_palette_items"

    id = Column(Integer, primary_key=True, index=True)
    palette_id = Column(
        Integer, ForeignKey("shared_palettes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    colorway_id = Column(
        Integer, ForeignKey("yarn_colorways.id", ondelete="CASCADE"), nullable=False, index=True
    )
    position = Column(Integer, default=0, nullable=False)
    role_label = Column(String(80), nullable=True)


class SharedPaletteTag(Base):
    __tablename__ = "shared_palette_tags"
    __table_args__ = (UniqueConstraint("palette_id", "tag_id", name="uq_palette_tag"),)

    id = Column(Integer, primary_key=True, index=True)
    palette_id = Column(
        Integer, ForeignKey("shared_palettes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    tag_id = Column(
        Integer, ForeignKey("palette_tags.id", ondelete="CASCADE"), nullable=False, index=True
    )
    added_by_email = Column(String(255), nullable=True)


class SharedPaletteReaction(Base):
    __tablename__ = "shared_palette_reactions"
    __table_args__ = (
        UniqueConstraint(
            "palette_id", "member_email", "reaction_type", name="uq_palette_member_reaction"
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    palette_id = Column(
        Integer, ForeignKey("shared_palettes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    member_email = Column(String(255), nullable=False, index=True)
    reaction_type = Column(String(32), nullable=False)
