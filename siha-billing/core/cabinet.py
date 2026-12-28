"""Request contracts shared by the customer API and trusted bot handlers."""
from base64 import b64decode
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


Number = Annotated[int, Field(strict=True, gt=0, lt=2**31)]
RecordID = Annotated[int, Field(strict=True, gt=0, lt=2**63)]


class Selection(Input):
    operation: Literal["purchase", "renew", "upgrade", "trial"]
    tariff_id: RecordID
    devices: Number
    promo_code: str | None = Field(default=None, min_length=1, max_length=48)
    referral_kopecks: int = Field(default=0, strict=True, ge=0, lt=2**53)


class Checkout(Selection):
    order_id: UUID


class Invitation(Input):
    invitation: UUID


class Renewal(Input):
    enabled: bool = Field(strict=True)


class Phone(Input):
    phone: str = Field(max_length=48)


class DeviceAction(Input):
    action: Literal["remove", "reset", "block", "unblock", "rotate"]
    device_num: Number | None = None

    @model_validator(mode="after")
    def check_target(self):
        if (self.action == "reset") != (self.device_num is None):
            raise ValueError("Select exactly one device except on reset")
        return self


class Attachment(Input):
    name: str = Field(min_length=1, max_length=120, pattern=r"^[^/\\:\x00-\x1f\x7f]+$")
    content: SecretStr = Field(min_length=4, max_length=2796204)

    def decode(self) -> bytes:
        data = b64decode(self.content.get_secret_value(), validate=True)
        if not 1 <= len(data) <= 2 * 1024 * 1024:
            raise ValueError("Invalid attachment size")
        return data


class Message(Input):
    request_id: UUID
    text: str = Field(default="", max_length=4000)
    attachment: Attachment | None = None

    @model_validator(mode="after")
    def check_message(self):
        if "\0" in self.text or (not self.text.strip() and self.attachment is None):
            raise ValueError("Empty or invalid message")
        return self


class Question(Message):
    topic: Literal["payment", "connection", "devices", "draw", "other"] = "other"


class Reply(Message):
    session_id: RecordID


class Close(Input):
    session_id: RecordID
