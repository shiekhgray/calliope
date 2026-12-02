from sqlalchemy import BigInteger, Column, Integer
from pgvector.sqlalchemy import Vector

from .database import Base


class TrackVectorEmbed(Base):
    """Pretrained PANNs CNN14 audio embedding — the default similarity space and
    (post-rebase) the space the Music Map projects. 2048-dim, no weight groups."""
    __tablename__ = "track_vectors_embed"

    track_id = Column(Integer, primary_key=True)
    embedding = Column(Vector(2048), nullable=False)
    file_mtime = Column(BigInteger, nullable=False)
