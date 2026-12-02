from dataclasses import dataclass, field
from typing import Any


class WhatsAppPolicyError(ValueError):
    pass


class InboundEventError(WhatsAppPolicyError):
    pass


class WhatsAppCloudError(RuntimeError):
    def __init__(self, message, *, code='', http_status=None, retryable=False, ambiguous=False, request_id=''):
        super().__init__(message)
        self.code = str(code)[:120]
        self.http_status = http_status
        self.ambiguous = bool(ambiguous)
        self.retryable = bool(retryable and not ambiguous)
        self.request_id = str(request_id)[:255]


@dataclass(frozen=True)
class WhatsAppCloudResult:
    external_message_id: str
    request_id: str = ''
    response_json: dict[str, Any] | None = None


@dataclass(frozen=True)
class WhatsAppMediaUploadResult:
    external_media_id: str
    request_id: str = ''


@dataclass(frozen=True)
class ProviderAccount:
    external_id: str
    configuration: dict = field(default_factory=dict)
