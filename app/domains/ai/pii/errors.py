"""Failures of personal-data masking: the request is blocked, nothing is sent to the AI provider."""

from app.core.errors import AppError


class PiiMaskingError(AppError):
    status_code = 503
    code = "PII_MASKING_UNAVAILABLE"
    title = "Personal data protection is unavailable"

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(
            "Защита персональных данных временно недоступна, запрос не отправлен. Попробуйте ещё раз.",
            extra={"retryable": True, "reason": reason},
        )


class PiiGuardError(PiiMaskingError):
    """A provider client was called without the masking wrapper."""

    def __init__(self) -> None:
        super().__init__("unmasked_provider_call")
