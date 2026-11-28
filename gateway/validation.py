"""Input validation shared by the HTTP API and the trial state machine."""

from __future__ import annotations

import math
import urllib.parse

MAX_TARGET_LENGTH = 2048


class ValidationError(ValueError):
    pass


def validate_target_url(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValidationError("目标地址必须是文本")
    value = raw.strip()
    if not value:
        raise ValidationError("目标地址不能为空")
    if len(value) > MAX_TARGET_LENGTH:
        raise ValidationError(f"目标地址不能超过 {MAX_TARGET_LENGTH} 个字符")
    if any(character in value for character in " \t\r\n"):
        raise ValidationError("目标地址不能包含空白字符或换行")
    if any(ord(character) < 32 for character in value):
        raise ValidationError("目标地址包含控制字符")
    try:
        parts = urllib.parse.urlsplit(value)
        port = parts.port  # noqa: F841 - accessing validates the port
    except ValueError as exc:
        raise ValidationError(f"目标地址格式不正确：{exc}") from exc
    if parts.scheme.lower() not in {"http", "https"}:
        raise ValidationError("目标地址必须以 http:// 或 https:// 开头")
    if not parts.hostname:
        raise ValidationError("目标地址缺少主机名")
    if parts.username or parts.password:
        raise ValidationError("目标地址不能携带用户名或密码")
    if parts.fragment:
        raise ValidationError("目标地址不能包含 # 片段")
    return value


def validate_deadline_seconds(
    raw: object, *, minimum: float, maximum: float
) -> float:
    if isinstance(raw, bool) or raw is None:
        raise ValidationError("确认时限必须是数字（秒）")
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValidationError("确认时限必须是数字（秒）") from exc
    if not math.isfinite(value):
        raise ValidationError("确认时限必须是有限数字")
    if value < minimum or value > maximum:
        raise ValidationError(
            f"确认时限必须在 {minimum:g} 到 {maximum:g} 秒之间"
        )
    return value


def validate_probe_path(raw: object) -> str:
    """Normalize a relative path used against the trial candidate.

    The probe always appends to the configured candidate URL; an absolute URL
    or a scheme-relative path would let an operator probe somewhere that is
    not the trial target, so both are rejected.
    """

    if raw is None or raw == "":
        return ""
    if not isinstance(raw, str):
        raise ValidationError("探测路径必须是文本")
    value = raw.strip()
    if not value:
        return ""
    if len(value) > 1024:
        raise ValidationError("探测路径不能超过 1024 个字符")
    if any(ord(character) < 32 for character in value):
        raise ValidationError("探测路径包含控制字符")
    lowered = value.lower()
    if lowered.startswith(("http://", "https://", "//")):
        raise ValidationError("探测路径必须是相对路径，不能是完整 URL")
    if "#" in value:
        raise ValidationError("探测路径不能包含 # 片段")
    if not value.startswith("/"):
        value = "/" + value
    return value
