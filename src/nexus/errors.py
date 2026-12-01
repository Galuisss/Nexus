"""Errors shared by the control service and runtime adapter."""

from typing import Any


class NexusError(Exception):
    def __init__(
        self,
        message: str,
        code: int | str | None = None,
        data: Any = None,
        status_code: int = 400,
        *,
        values: tuple = (),
    ):
        self.message_template = message if values else None
        self.message_values = values
        if values:
            message = message.format(*values)
        super().__init__(message)
        self.message = message
        self.code = code
        self.data = data
        self.status_code = status_code

    def detail(self) -> dict:
        detail = {"message": self.message}
        if self.code is not None:
            detail["code"] = self.code
        if self.data is not None:
            detail["data"] = self.data
        if self.message_template:
            detail.update(messageTemplate=self.message_template, messageValues=self.message_values)
        return detail
