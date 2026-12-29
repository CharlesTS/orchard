"""UTF-8 JSON lines over private stdio. Only the parent controls its lifetime."""

import json
import logging
import stages
import os
import sys
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from typing import BinaryIO

MAX_REQUEST = 16 * 1024
MAX_REPLY = 4 * 1024 * 1024
MAX_CACHE_REPLY = 9 * 1024 * 1024


def receive(pipe: BinaryIO) -> dict:
    line = pipe.readline(MAX_REQUEST)
    if not line:
        raise EOFError
    if not line.endswith(b"\n"):
        raise ValueError
    value = json.loads(line.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError
    return value


def send(pipe: BinaryIO, value: dict) -> None:
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    if len(payload) > (MAX_CACHE_REPLY if value.get("status") == "cache" else MAX_REPLY):
        payload = b'{"status":"error","error":"limit"}\n'
    pipe.write(payload)
    pipe.flush()


def run(source: BinaryIO, target: BinaryIO) -> None:
    def ask_code() -> str:
        send(target, {"status": "2fa"})
        return receive(source)["code"]

    @stages.phase("challenge")
    def prompt(method: str, sms: bool) -> dict:
        send(target, {"status": "2fa", "method": method, "can_sms": sms})
        return receive(source)

    writing = False
    try:
        with ExitStack() as stack:
            request = receive(source)
            if "ai" in request:
                # Separate one-shot worker. No iCloud login, cache or service state.
                import ai_provider
                send(target, ai_provider.command(request))
                return
            if request.get("vault"):
                import vault
                send(target, vault.command(request))
                return
            if request.get("cache") == "load":
                import cache
                send(target, cache.load(request))
                return
            session = calendar = login = None
            first = True
            while True:
                with stages.measure(request.get("timings") is True) as sample:
                    if first:
                        first = False
                        from adapters import ReminderSession, read
                        if request.get("persistent") is True:
                            if request.get("kind") == "calendar":
                                from calendar_sync import CalendarSession
                                calendar = CalendarSession()
                                stack.callback(calendar.close)
                                scope = (request.get("account"), request.get("china"), request.get("password"))
                            else:
                                import reminder_sync
                                session = ReminderSession(stack)
                    writing = request.get("change") is not None
                    if calendar is not None and (
                        request.get("kind") != "calendar" or request.get("workspace") is not True
                        or request.get("persistent") is not True or request.get("sync") is not True
                        or request.get("resume") is True
                        or scope != (request.get("account"), request.get("china"), request.get("password"))
                    ):
                        send(target, {"status": "error", "error": "unsupported"})
                        return
                    caching = request.get("workspace") is True and request.get("cache") is True
                    ticket = checkpoint = None
                    with stages.phase("load"):
                        if caching:
                            import cache
                            ticket = cache.begin(request, login)
                            if ticket is not None:
                                if login is None and not request.get("remember") and (
                                    calendar is not None or (session and request.get("resume") is True)
                                ):
                                    checkpoint = cache.restore(ticket)
                                login = ticket.login
                    if writing:
                        stages.count("writing")
                    elif request.get("remember"):
                        stages.count("login")
                    elif caching and ticket is None:
                        stages.count("cache_error")
                    with stages.phase("other"):
                        result = read(request, prompt if session else ask_code, session, calendar, checkpoint)
                    del request
                    if writing and result.get("status") == "ok" and result.get("verified") is not True:
                        result = {"status": "error", "error": "unknown"}
                    with stages.phase("save"):
                        if caching:
                            checkpoint = None
                            if ticket and not writing and result.get("status") == "ok":
                                if calendar is not None:
                                    checkpoint = calendar.export_checkpoint()
                                elif session and session.service is not None:
                                    import reminder_sync
                                    checkpoint = reminder_sync.export_checkpoint(session.service)
                            saved = cache.finish(ticket, result, checkpoint)
                            if result.get("status") == "ok":
                                result["cache_saved"] = saved
                    if sample:
                        result["timings"] = sample.report()
                        result["timings"]["reused"] = bool(ticket and ticket.reused)
                send(target, result)
                if calendar is not None:
                    if result.get("status") != "ok":
                        return
                elif not session or session.query is None or result.get("error") in ("auth", "access"):
                    return
                del result
                writing = False
                try:
                    request = receive(source)
                except EOFError:
                    return
    except Exception:
        send(target, {"status": "error", "error": "unknown" if writing else "failed"})


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    source, target = sys.stdin.buffer, sys.stdout.buffer
    with open(os.devnull, "w", encoding="utf-8") as sink, redirect_stdout(sink), redirect_stderr(sink):
        run(source, target)
