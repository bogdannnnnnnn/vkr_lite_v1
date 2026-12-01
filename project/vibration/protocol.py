import hashlib
import hmac
import json
import math
import re
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
    model_validator,
)
from typing import Literal, Optional

SERVICE_UUID = "8a100001-16a0-4abc-8000-098765432100"
DATA_UUID = "8a100002-16a0-4abc-8000-098765432100"
COMMAND_UUID = "8a100003-16a0-4abc-8000-098765432100"


class Packet(BaseModel):
    model_config = ConfigDict(extra="forbid")
    protocol: Literal[3] = 3
    device_id: str
    boot_id: str
    message_id: StrictInt = Field(ge=0, le=2**53 - 1)
    type: Literal["samples", "features", "status", "event"] = "samples"
    odr: Literal[100, 800] = 800
    profile: str = "800-4g-v1"
    algorithm: Literal["v1"] = "v1"
    mode: str = "default"
    uptime_ms: StrictInt = Field(ge=0, le=2**53 - 1)
    captured_ms: StrictInt = Field(ge=0, le=2**53 - 1)
    first_seq: StrictInt = Field(default=0, ge=0, le=2**53 - 1)
    samples: list[list[StrictInt]] = Field(default_factory=list, max_length=800)
    features: Optional[dict] = None
    status: dict = Field(default_factory=dict)
    quality: list[str] = Field(default_factory=list, max_length=16)
    backlog: bool = False

    @field_validator("device_id", "boot_id", "profile", "mode")
    @classmethod
    def identifier(cls, v):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", v):
            raise ValueError("Invalid identifier")
        return v

    @model_validator(mode="after")
    def check(self):
        if self.profile != f"{self.odr}-4g-v1":
            raise ValueError("Profile mismatch")
        if self.captured_ms > self.uptime_ms + 1000:
            raise ValueError("Time is in the future")
        if self.samples and (
            self.status.get("ok") is not True or self.status.get("devid") != 229
        ):
            raise ValueError("Sensor identity is not verified")
        for row in self.samples:
            if len(row) != 3 or any(abs(x) > 32768 or x == 32768 for x in row):
                raise ValueError("Invalid XYZ")
        if self.type == "samples" and not self.samples:
            raise ValueError("Empty samples")
        if self.features is not None:
            v = self.features.get("vector")
            expected = 24 if self.odr == 100 else 33
            if (
                not isinstance(v, list)
                or len(v) != expected
                or any(type(x) not in (float, int) or not math.isfinite(x) for x in v)
            ):
                raise ValueError("Invalid features")
            axes = self.features.get("axes", [])
            if not isinstance(axes, list) or len(axes) != 3:
                raise ValueError("Expected three axes")
            for a in axes:
                if not isinstance(a, dict):
                    raise ValueError("Invalid axis")
                for k in ("mean", "rms", "peak", "p2p", "crest", "kurtosis"):
                    if type(a.get(k)) not in (float, int) or not math.isfinite(a[k]):
                        raise ValueError("Invalid axis metric")
                bands = a.get("bands", [])
                if len(bands) != (3 if self.odr == 100 else 6) or any(
                    type(v) not in (int, float) or not math.isfinite(v) or v < 0
                    for v in bands
                ):
                    raise ValueError("Invalid band powers")
        return self


def sign(token, payload):
    return hmac.new(token.encode(), payload, hashlib.sha256).hexdigest()


def digest(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
