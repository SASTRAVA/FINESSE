from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_IDENTIFIER = r"^[a-z][a-z0-9_-]{0,63}$"
_CONNECTOR = r"^[a-z][a-z0-9_-]{0,63}$"
_PERMISSION = r"^tool:[a-z][a-z0-9_]{0,63}:invoke$"
SUPPORTED_CONNECTORS = frozenset({"github", "gdrive", "sharepoint"})


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)


class TenantBusinessProfile(StrictModel):
    industry: str = Field(min_length=1, max_length=120)
    goals: list[str] = Field(min_length=1, max_length=20)
    constraints: list[str] = Field(default_factory=list, max_length=20)
    approved_connectors: list[str] = Field(default_factory=list, max_length=30)
    llm_preference: Literal["local", "cloud"]

    @model_validator(mode="after")
    def validate_profile(self) -> TenantBusinessProfile:
        for field_name in ("goals", "constraints"):
            values = getattr(self, field_name)
            if any(not value or len(value) > 500 for value in values):
                raise ValueError(f"{field_name} entries must be 1-500 characters")
        if len(set(self.approved_connectors)) != len(self.approved_connectors):
            raise ValueError("approved_connectors must not contain duplicates")
        if any(not re.fullmatch(_CONNECTOR, item)
               for item in self.approved_connectors):
            raise ValueError("approved connector IDs must be lowercase identifiers")
        unsupported = set(self.approved_connectors) - SUPPORTED_CONNECTORS
        if unsupported:
            raise ValueError("unsupported approved connectors: " + ", ".join(sorted(unsupported)))
        return self


class AutomationStep(StrictModel):
    capability: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    inputs: dict = Field(default_factory=dict, max_length=50)


class AutomationDefinition(StrictModel):
    automation_id: str = Field(pattern=_IDENTIFIER)
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=1000)
    trigger: Literal["manual", "daily", "weekly", "connector_event"]
    steps: list[AutomationStep] = Field(min_length=1, max_length=20)
    permissions: list[str] = Field(min_length=1, max_length=20)
    external_side_effects: list[
        Literal["email_send", "crm_write", "github_issue_create"]
    ] = Field(default_factory=list, max_length=10)
    approval_required: bool

    @model_validator(mode="after")
    def validate_permissions(self) -> AutomationDefinition:
        if len(set(self.permissions)) != len(self.permissions):
            raise ValueError("permissions must not contain duplicates")
        if any(not re.fullmatch(_PERMISSION, item)
               for item in self.permissions):
            raise ValueError("permissions must name individual tool capabilities")
        if len(set(self.external_side_effects)) != len(self.external_side_effects):
            raise ValueError("external_side_effects must not contain duplicates")
        return self


class AutomationPackManifest(StrictModel):
    schema_version: Literal["1"]
    pack_id: str = Field(pattern=_IDENTIFIER)
    version: str = Field(pattern=r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
    tier: str = Field(default="starter", pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    required_connectors: list[str] = Field(default_factory=list, max_length=30)
    automations: list[AutomationDefinition] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def validate_pack(self) -> AutomationPackManifest:
        if len(set(self.required_connectors)) != len(self.required_connectors):
            raise ValueError("required_connectors must not contain duplicates")
        if any(not re.fullmatch(_CONNECTOR, item)
               for item in self.required_connectors):
            raise ValueError("required connector IDs must be lowercase identifiers")
        unsupported = set(self.required_connectors) - SUPPORTED_CONNECTORS
        if unsupported:
            raise ValueError("unsupported required connectors: " + ", ".join(sorted(unsupported)))
        automation_ids = [item.automation_id for item in self.automations]
        if len(set(automation_ids)) != len(automation_ids):
            raise ValueError("automation IDs must be unique within a pack")
        return self
