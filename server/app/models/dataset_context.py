"""Dataset context v1. Content and version identifiers are append-only."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import Column, ForeignKey, Integer, String, Text

from app.analysis.operations import AggregateMeasure, Predicate
from app.storage.sqlite.session import Base


class DBContextVersion(Base):
    __tablename__ = 'dataset_context_versions'

    sequence = Column(Integer, primary_key=True)
    id = Column(String, nullable=False, unique=True)
    dataset_id = Column(String, ForeignKey('datasets.id', ondelete='CASCADE'), nullable=False, index=True)
    document = Column(Text, nullable=False)


Name = Annotated[str, StringConstraints(min_length=1, max_length=255)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class ContextModel(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Assertion(ContextModel):
    text: Description
    basis: Literal['documented', 'user_confirmed', 'unconfirmed_inference']

    @property
    def established(self):
        return self.basis != 'unconfirmed_inference'


class ColumnContext(ContextModel):
    meaning: Assertion | None = None
    unit: Assertion | None = None


class Grain(ContextModel):
    meaning: Assertion
    keys: list[Name] = Field(default_factory=list, max_length=32)


class TableContext(ContextModel):
    meaning: Assertion | None = None
    grain: Grain | None = None
    columns: dict[Name, ColumnContext] = Field(default_factory=dict, max_length=256)


class ColumnPair(ContextModel):
    from_column: Name
    to_column: Name


class RelationshipContext(ContextModel):
    from_table: Name
    to_table: Name
    column_pairs: list[ColumnPair] = Field(min_length=1, max_length=32)
    meaning: Assertion


class MetricContext(ContextModel):
    table: Name
    definition: Assertion
    measure: AggregateMeasure | None = None
    aliases: list[Name] = Field(default_factory=list, max_length=16)
    required_filters: list[Predicate] = Field(default_factory=list, max_length=16)
    required_grouping: list[Name] | None = Field(default=None, max_length=16)
    # Describe a known gap without inventing an executable replacement.
    unsupported_operation: Description | None = None


class DatasetContext(ContextModel):
    version: Literal[1]
    purpose: Assertion | None = None
    tables: dict[Name, TableContext] = Field(default_factory=dict, max_length=128)
    relationships: list[RelationshipContext] = Field(default_factory=list, max_length=128)
    metrics: dict[Name, MetricContext] = Field(default_factory=dict, max_length=128)
    terminology: dict[Name, Assertion] = Field(default_factory=dict, max_length=128)
    limitations: list[Assertion] = Field(default_factory=list, max_length=128)
    ambiguities: list[Assertion] = Field(default_factory=list, max_length=128)
