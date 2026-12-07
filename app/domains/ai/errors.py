"""User-facing texts for AI provider failures. The provider's own error text never reaches the user."""

from app.domains.ai.llm import LLMError, LLMTimeoutError

PROVIDER_OVERLOADED = "Сервис ИИ перегружен. Попробуйте через минуту."
PROVIDER_UNAVAILABLE = "Сервис ИИ временно недоступен. Попробуйте ещё раз."


def seconds_text(seconds: float) -> str:
    return f"{seconds:g}"


def provider_message(exc: LLMError, model_name: str) -> str:
    """A safe, actionable message for an agent run that failed on the model call."""
    if isinstance(exc, LLMTimeoutError):
        if exc.phase == "first_token":
            return (
                f"Модель {model_name} не начала отвечать за {seconds_text(exc.seconds)} секунд. "
                "Попробуйте ещё раз или выберите другую модель."
            )
        return (
            f"Модель {model_name} перестала отвечать: ответа не было {seconds_text(exc.seconds)} секунд. "
            "Попробуйте ещё раз или выберите другую модель."
        )
    if exc.status_code == 429:
        return PROVIDER_OVERLOADED
    return PROVIDER_UNAVAILABLE


def action_timeout_message(description: str, seconds: float) -> str:
    return f"Действие «{description}» не завершилось за {seconds_text(seconds)} секунд. Попробуйте ещё раз."
