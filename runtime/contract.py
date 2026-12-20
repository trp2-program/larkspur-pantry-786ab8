"""Types shared by the fixed runtime and an agent-written decision module (D33).

A module provides three plain functions:
    customer_text(event, read) -> str | None     text to read with a model, if any
    fetch(event, reading, read) -> dict          facts, using read-only service calls
    decide(event, facts, reading) -> Decision    pure: no service calls, no clock, no randomness
"""

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# refund, exchange, store_credit, replacement, question, other, and any intent the client's spec adds
Intent = str


class Claims(BaseModel):
    """These claims, and any the client's spec adds; a claim the reading does not hold is False."""

    model_config = ConfigDict(extra="allow")
    unused: bool = False
    defective: bool = False
    damaged_on_arrival: bool = False
    wrong_item: bool = False
    missing_parts: bool = False
    injury_or_safety: bool = False
    legal_threat: bool = False
    is_gift_recipient: bool = False

    @model_validator(mode="before")
    @classmethod
    def _true_or_false(cls, claims):
        if not isinstance(claims, dict):
            return claims
        return {k: v for k, v in claims.items() if isinstance(v, bool)}

    def __getattr__(self, name: str):
        try:
            return super().__getattr__(name)
        except AttributeError:
            if name.startswith("_"):
                raise
            return False


class Reading(BaseModel):
    """What a model may say about a customer's message: facts only, never amounts or actions (D19)."""

    model_config = ConfigDict(extra="ignore")
    intent: Intent = "other"
    order_number: str | None = None
    email: str | None = None
    items: list[str] = Field(default_factory=list)
    claims: Claims = Field(default_factory=Claims)
    # values only the customer can give, named as in the client's spec, such as week or address
    details: dict[str, str] = Field(default_factory=dict)
    instruction_like_text: bool = False

    @field_validator("intent", mode="before")
    @classmethod
    def _some_intent(cls, intent):
        return intent or "other"

    @field_validator("items", mode="before")
    @classmethod
    def _named(cls, items):
        # an item given as an object is known by its name
        if not isinstance(items, list):
            return items
        return [i.get("name") or i.get("title") or str(i) if isinstance(i, dict) else i for i in items]

    @field_validator("details", mode="before")
    @classmethod
    def _given_only(cls, details):
        return {k: str(v) for k, v in (details or {}).items() if v not in (None, "")}


class Action(BaseModel):
    """One service call. `key` holds business facts the idempotency key is derived from (D11).

    If the service refuses with one of the `else_on` codes, `else_actions` run instead.
    """

    tool: str
    args: dict = Field(default_factory=dict)
    key: list[str] | None = None
    else_on: list[str] = Field(default_factory=lambda: ["out_of_stock"])
    else_actions: list["Action"] = Field(default_factory=list)

    @field_validator("key", mode="before")
    @classmethod
    def _key_as_text(cls, key):
        """Key parts are text; nested parts and numbers are flattened into it rather than refused."""
        if key is None or isinstance(key, str):
            return key if key is None else [key]
        parts = []
        for part in key:
            parts += [str(p) for p in part] if isinstance(part, list | tuple) else [str(part)]
        return parts


class Approval(BaseModel):
    request: Action
    then: list[Action]
    if_rejected: list[Action] = Field(default_factory=list)


class Decision(BaseModel):
    actions: list[Action] = Field(default_factory=list)
    approval: Approval | None = None
    summary: str = ""
    clauses: list[str] = Field(default_factory=list)
