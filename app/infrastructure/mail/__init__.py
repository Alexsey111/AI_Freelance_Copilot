"""Пакеты инфраструктуры: почта на отправку."""

from app.infrastructure.mail.smtp import MailError, SmtpSender, SmtpSettings

__all__ = ["MailError", "SmtpSender", "SmtpSettings"]
