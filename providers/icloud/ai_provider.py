"""Stateless, explicitly invoked chat-completions adapter. No calendar access."""

from datetime import date, datetime
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

import requests
from urllib3.exceptions import ReadTimeoutError

import vault


_FORMAT = "orchard.ai.v1"
_MAX_RESPONSE = 128 * 1024
_FIELDS = {"endpoint", "model", "key"}
_SYSTEM = """你是日程草稿助手。只输出单个 JSON 对象，不执行操作，不返回工具调用。
根据用户明确需求，返回 {"items":[{"title":"标题","reminder":false,"date":"YYYY-MM-DD","time":"HH:MM","end":"HH:MM","notes":"","priority":0,"category":""}]}。
最多 6 项，所有字段必填。标题不超过 200 字，备注不超过 1000 字，category 为用户指定的分类名或简短类别关键词，最多 64 字，不清楚留空。
将日期和时间转换到给出的用户本机时区，使用 24 小时制。日程必须有日期，定时日程结束晚于开始且在同一天，全天日程 time 和 end 均为空，priority 为 0。
提醒事项 reminder 为 true，end 为空，日期和时间可留空，无日期必须无时间，priority 为 0 无、1 高、5 中、9 低。
必要信息不明确、时区有歧义、任务要求查询已有数据或无法按以上格式表达时，只返回 {"question":"请用户补充的简短问题"}。"""


class _Failure(Exception):
    """Only a fixed error code may be returned to the caller."""


def _endpoint(text: str) -> str:
    value = text.strip().rstrip("/")
    try:
        parsed = urlsplit(value)
        if (not 0 < len(value) <= 1024 or parsed.scheme != "https" or not parsed.hostname
                or any(c in value for c in "\\?#@") or not value.isprintable()
                or any(c.isspace() for c in value) or parsed.port == 0):
            raise _Failure("endpoint")
    except ValueError:
        raise _Failure("endpoint") from None
    return value


def _settings(endpoint: str, model: str, key: str) -> dict:
    endpoint = _endpoint(endpoint)
    model, key = model.strip(), key.strip()
    if not 0 < len(model) <= 200 or not model.isprintable():
        raise _Failure("config")
    if not re.fullmatch(r"[!-~]{1,2048}", key) or key in model or key in endpoint:
        raise _Failure("key")
    return dict(format=_FORMAT, endpoint=endpoint, model=model, key=key)


def _load(path: Path) -> dict | None:
    try:
        with path.open("rb") as stream:
            sealed = stream.read(32769)
    except FileNotFoundError:
        return None
    if len(sealed) > 32768:
        raise vault.VaultError
    obj = json.loads(vault._dpapi(sealed, decrypt=True))
    if (not isinstance(obj, dict) or obj.keys() != _FIELDS | {"format"}
            or obj["format"] != _FORMAT or not all(isinstance(v, str) for v in obj.values())):
        raise vault.VaultError
    try:
        return _settings(obj["endpoint"], obj["model"], obj["key"])
    except _Failure:
        raise vault.VaultError from None


def _config(request: dict) -> dict | None:
    # Reuse the existing process lock and DPAPI writer, with a separate file.
    # No lock is held across HTTP or while parsing model output.
    action = request["ai"]
    with vault._locked_path() as icloud:
        path = icloud.with_name("ai.dpapi")
        if path.is_symlink() or path.is_junction():
            raise vault.VaultError
        path.with_suffix(".tmp").unlink(missing_ok=True)
        if action == "clear":
            path.unlink(missing_ok=True)
            return None
        if action in ("load", "plan"):
            current = _load(path)
            # A second window may have switched providers since preview.
            # Never route this prompt to a destination the user did not see.
            if action == "plan" and current and any(
                    current[field] != request[field] for field in ("endpoint", "model")):
                raise _Failure("changed")
            return current
        endpoint = _endpoint(request["endpoint"])
        key = request["key"]
        if not key:
            previous = _load(path)
            if not previous or previous["endpoint"] != endpoint:
                raise _Failure("key")
            key = previous["key"]
        settings = _settings(endpoint, request["model"], key)
        if action == "save":
            vault._write(path, settings)
        return settings


def _messages(request: dict) -> list[dict]:
    if request["ai"] == "test":
        return [{"role": "user", "content": "Reply only OK."}]
    now, zone, prompt = request["now"], request["zone"], request["prompt"].strip()
    try:
        instant = datetime.fromisoformat(now)
    except ValueError:
        raise _Failure("config") from None
    if (instant.utcoffset() is None or not re.fullmatch(r"[A-Za-z0-9+._/:-]{1,96}", zone)
            or not 0 < len(prompt) <= 3000):
        raise _Failure("config")
    context = f"\n用户本机当前时间 {instant.isoformat(timespec='minutes')}，时区 {zone}。"
    return [{"role": "system", "content": _SYSTEM + context},
            {"role": "user", "content": prompt}]


def _chat(settings: dict, request: dict) -> str:
    endpoint, key = settings["endpoint"], settings["key"]
    if not endpoint.endswith("/chat/completions"):
        endpoint += "/chat/completions"
    test = request["ai"] == "test"
    data = dict(model=settings["model"], messages=_messages(request), max_tokens=16 if test else 3072)
    if key in request.get("prompt", ""):
        raise _Failure("key")
    with requests.Session() as session:
        session.trust_env = False
        with session.post(endpoint, json=data, headers={"Authorization": f"Bearer {key}"},
                          allow_redirects=False, stream=True, verify=True,
                          timeout=(5, 10 if test else 55)) as response:
            if response.status_code != 200:
                code = {401: "auth", 403: "auth", 408: "timeout", 429: "limit", 504: "timeout"}
                raise _Failure(code.get(response.status_code, "failed"))
            raw = bytearray()
            for chunk in response.iter_content(8192):
                if len(raw) + len(chunk) > _MAX_RESPONSE:
                    raise _Failure("response")
                raw.extend(chunk)
    try:
        envelope = json.loads(raw)
        choice = envelope["choices"][0]
        message = choice["message"]
        if message.get("tool_calls") or message.get("function_call") or message.get("refusal"):
            raise _Failure("response")
        content = message.get("content")
        # A reasoning model can consume the small connection-test token budget.
        if test and not content and choice.get("finish_reason") == "length":
            content = message.get("reasoning_content")
        if (not isinstance(content, str) or not content.strip() or key in content
                or (not test and choice.get("finish_reason") not in (None, "stop"))):
            raise _Failure("response")
        return content.strip()
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, RecursionError):
        raise _Failure("response") from None


def _text(value: object, maximum: int, multiline: bool = False) -> bool:
    return (isinstance(value, str) and len(value) <= maximum
            and all(c.isprintable() or multiline and c in "\r\n\t" for c in value))


def _item(value: object) -> bool:
    if (not isinstance(value, dict)
            or value.keys() != {"title", "reminder", "date", "time", "end", "notes", "priority", "category"}
            or not _text(value["title"], 200) or not value["title"].strip()
            or not _text(value["notes"], 1000, multiline=True) or not _text(value["category"], 64)
            or type(value["reminder"]) is not bool or type(value["priority"]) is not int
            or value["priority"] not in (0, 1, 5, 9)):
        return False
    day, start, end = value["date"], value["time"], value["end"]
    if not (_text(day, 10) and _text(start, 5) and _text(end, 5)):
        return False
    if day and date.fromisoformat(day).isoformat() != day:
        return False
    if any(t and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", t) for t in (start, end)):
        return False
    if value["reminder"]:
        return not end and (not start or bool(day))
    return bool(day) and value["priority"] == 0 and (not start and not end or bool(start) and start < end)


def _draft(content: str, key: str) -> dict:
    def checked_object(pairs: list[tuple[str, object]]) -> dict:
        # Check decoded strings, including escaped characters. Ambiguous
        # duplicate JSON keys must never change what a user is asked to save.
        if any(isinstance(value, str) and key in value for _, value in pairs):
            raise _Failure("response")
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise _Failure("response")
        return obj

    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", content, flags=re.I | re.S)
    proposal = json.loads(fence[1] if fence else content, object_pairs_hook=checked_object)
    if not isinstance(proposal, dict):
        raise _Failure("response")
    if proposal.keys() == {"question"}:
        if _text(proposal["question"], 300) and proposal["question"].strip():
            return dict(status="ok", question=proposal["question"])
    elif proposal.keys() == {"items"}:
        items = proposal["items"]
        if isinstance(items, list) and 1 <= len(items) <= 6 and all(_item(i) for i in items):
            return dict(status="ok", items=items)
    raise _Failure("response")


def command(request: dict) -> dict:
    """One request per process. Secrets, headers and upstream errors stay private."""
    try:
        action = request.get("ai")
        fields = {"load": set(), "clear": set(), "test": _FIELDS, "save": _FIELDS,
                  "plan": {"prompt", "now", "zone", "endpoint", "model"}}
        if (not isinstance(action, str) or action not in fields
                or request.keys() != fields[action] | {"ai"}
                or not all(isinstance(v, str) for v in request.values())):
            raise _Failure("config")
        settings = _config(request)
        if action in ("load", "save", "clear"):
            return dict(status="ok", configured=bool(settings),
                        endpoint=settings["endpoint"] if settings else "",
                        model=settings["model"] if settings else "")
        if not settings:
            raise _Failure("config")
        content = _chat(settings, request)
        return {"status": "ok"} if action == "test" else _draft(content, settings["key"])
    except _Failure as exc:
        error = exc.args[0]
    except vault.VaultError:
        error = "storage"
    except (requests.Timeout, TimeoutError, ReadTimeoutError):
        error = "timeout"
    except requests.RequestException as exc:
        error = "timeout" if isinstance(exc.__context__, ReadTimeoutError) else "network"
    except (ValueError, TypeError, RecursionError):
        error = "response"
    except Exception:
        error = "failed"
    return {"status": "error", "error": error}
