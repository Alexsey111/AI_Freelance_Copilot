"""Отправка писем: отчёт руководителю и алерты (этап 6).

Почему `smtplib` без библиотек: нужен один вид письма — текст + HTML, без вложений и шаблонов.
Своя обёртка в 60 строк дешевле, чем зависимость, которую надо обновлять.

Правила, которые здесь зафиксированы:
* пароль не попадает в лог и в текст ошибки — только «не удалось войти»;
* `starttls` включается явно (`SMTP_TLS=1`); 465 порт идёт через `SMTP_SSL`;
* отправитель по умолчанию — `SMTP_FROM`, иначе `SMTP_USER`: подставить «noreply@» без домена
  нельзя, письмо уйдёт в спам и отчёт никто не прочитает;
* ошибка отправки — `MailError` с понятной причиной, а не трейсбек `smtplib`.
"""

from __future__ import annotations

import contextlib
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage


class MailError(RuntimeError):
    """Почтовый сервер отказал: ошибка канала отправки."""


@dataclass(slots=True)
class SmtpSettings:
    host: str = ""
    port: int = 587
    user: str = ""
    password: str = ""
    sender: str = ""
    use_tls: bool = True
    use_ssl: bool = False
    timeout: int = 20

    @property
    def configured(self) -> bool:
        return bool(self.host and self.user and self.password)

    @property
    def from_address(self) -> str:
        return self.sender or self.user

    @classmethod
    def from_settings(cls, settings) -> SmtpSettings:
        return cls(
            host=getattr(settings, "smtp_host", "") or "",
            port=int(getattr(settings, "smtp_port", 587) or 587),
            user=getattr(settings, "smtp_user", "") or "",
            password=getattr(settings, "smtp_password", "") or "",
            sender=getattr(settings, "smtp_from", "") or "",
            use_tls=bool(getattr(settings, "smtp_tls", True)),
            use_ssl=bool(getattr(settings, "smtp_ssl", False)),
        )


class SmtpSender:
    """Одна точка отправки: отчёт, алерты, письмо клиенту — всё через неё."""

    def __init__(self, config: SmtpSettings, *, smtp_factory=None) -> None:
        self.config = config
        self._factory = smtp_factory

    def send(self, to: str, subject: str, text: str, html: str | None = None) -> None:
        if not self.config.configured:
            raise MailError(
                "почта для отправки не настроена: задайте SMTP_HOST, SMTP_USER, SMTP_PASSWORD"
            )
        if not to or "@" not in to:
            raise MailError(f"неверный адрес получателя: {to!r}")

        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = self.config.from_address
        message["To"] = to
        message.set_content(text)
        if html:
            message.add_alternative(html, subtype="html")

        context = ssl.create_default_context()
        try:
            if self.config.use_ssl:
                client = smtplib.SMTP_SSL(
                    self.config.host, self.config.port, timeout=self.config.timeout, context=context
                )
            else:
                client = smtplib.SMTP(
                    self.config.host, self.config.port, timeout=self.config.timeout
                )
        except OSError as exc:
            raise MailError(f"почтовый сервер недоступен: {self.config.host}:{self.config.port} — {exc}") from exc

        try:
            if self.config.use_tls and not self.config.use_ssl:
                client.starttls(context=context)
            client.login(self.config.user, self.config.password)
            client.send_message(message)
        except smtplib.SMTPAuthenticationError as exc:
            # Пароль в текст ошибки не попадает: только код отказа сервера.
            raise MailError(f"сервер не принял логин {self.config.user} (код {exc.smtp_code})") from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise MailError(f"письмо не отправлено: {exc}") from exc
        finally:
            # Закрытие не должно маскировать ошибку отправки.
            with contextlib.suppress(Exception):
                client.quit()
