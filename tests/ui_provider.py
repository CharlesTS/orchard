"""Offline child process for the #[cfg(test)] client. Never packaged."""
import json
import os
from pathlib import Path
import sys
import time
from datetime import date


def offline(event, _):
    if event.startswith("socket."):
        raise OSError("offline test")


sys.addaudithook(offline)
root = Path(os.environ["LOCALAPPDATA"])
assert root.is_absolute() and (root / ".orchard-qa").is_file()
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "providers/icloud"))
import cache
import vault


def send(value):
    print(json.dumps(value), flush=True)


def handle(req, login):
    if "ai" in req:
        import ai_provider

        def chat(settings, request):
            assert settings["endpoint"] == "https://offline.invalid/v1"
            if settings["model"] == "timeout":
                raise TimeoutError()
            if request["ai"] == "test":
                return "OK"
            assert set(request) == {"ai", "prompt", "zone", "now", "endpoint", "model"} and request["zone"]
            if request["prompt"] == "ask":
                return json.dumps({"question": "希望安排在哪一天？"})
            if request["prompt"] == "wait":
                time.sleep(5)
                return "{}"
            if request["prompt"] == "invalid":
                return "{}"
            if request["prompt"] == "batch":
                d = date.today().isoformat()
                def event(title, target, reminder=False):
                    return dict(title=title, category=target, reminder=reminder, date=d,
                                time="15:00", end="" if reminder else "15:45", notes="", priority=0)
                return json.dumps(dict(items=[event("本机复盘","工作"),event("云端回访","家庭日历"),
                                              event("批量提醒","云端清单",True),event("跳过安排","生活")]))
            if request["prompt"] == "unknown":
                return json.dumps(dict(items=[dict(title="待核对", category="家庭日历", reminder=False,
                    date=date.today().isoformat(), time="17:00",end="18:00",notes="",priority=0)]))
            assert request["prompt"] == "schedule"
            day = date.today().isoformat()
            return json.dumps({"items": [
                dict(title="工作评审", date=day, time="09:15", end="10:00", category="工作",
                     notes="准备材料", priority=0, reminder=False),
                dict(title="家庭会议", date=day, time="12:00", end="13:00", category="家庭日历",
                     notes="", priority=0, reminder=False),
                dict(title="整理记录", date=day, time="13:10", end="", category="云端清单",
                     notes="归档", priority=5, reminder=True),
                dict(title="假期", date=day, time="", end="", category="节假日",
                     notes="", priority=0, reminder=False),
            ]})

        ai_provider._chat = chat
        send(ai_provider.command(req))
        return False
    if "vault" in req:
        send(vault.command(req))
        return False
    if req.get("cache") == "load":
        snapshot = cache.load(req)
        if snapshot["calendar"] and snapshot["reminder"]:
            (root / "cache_hit").touch()
        send(snapshot)
        return False
    assert req["account"] == "demo@example.invalid" and req["workspace"]
    assert req["cache"] is True and req["persistent"] is True
    if login is None:
        with (root / f"{req['kind']}.starts").open("ab") as starts:
            starts.write(b"1")
    ticket = cache.begin(req, login)
    with (root / f"{req['kind']}.requests").open("ab") as log:
        log.write(b"1")
    result, keep_alive = remote(req)
    saved = cache.finish(ticket, result)
    if result["status"] == "ok":
        result["cache_saved"] = saved
    assert req["timings"] is True
    result["timings"] = {"calls": 3, "http": 11, "delta": 6, "discovery": 5,
                         "session_forbidden": int(result.get("error") == "access"),
                         "provider": 12, "ignored": "fixture-private-value",
                         "icloud_cn_calls": 3, "icloud_cn_ms": 11,
                         "list_delta": int(req["kind"] == "reminder"),
                         "batched": 2 if req["kind"] == "calendar" else 0,
                         "patched": int(req["kind"] == "calendar"),
                         "unchanged": int(req["kind"] == "calendar"),
                         "new_resource": int(req["kind"] == "calendar")}
    if req["kind"] == "reminder" and req["resume"] and result["status"] == "ok":
        result["timings"].update(session_probe=1, session_browser_rejected=1,
                                 session_exchange=1, session_renewed=1, session_rotated=1)
    send(result)
    return ticket.login if keep_alive and ticket is not None else False


def remote(req):
    reminder = req["kind"] == "reminder"
    saved = False
    if (root / "hold").exists():
        marker = root / f"{req['kind']}.inflight"
        marker.touch()
        try:
            deadline = time.monotonic() + 8
            while (root / "hold").exists():
                assert time.monotonic() < deadline, "UI never released the mock response"
                time.sleep(0.02)
        finally:
            marker.unlink(missing_ok=True)
    if reminder and req["password"]:
        assert req["password"] == "mock-secret"
        send({"status": "2fa", "method": "trusted_device", "can_sms": True})
        answer = json.loads(input())
        if answer.get("request_sms"):
            send({"status": "2fa", "method": "sms"})
            answer = json.loads(input())
        if answer.get("code") != "123456":
            return {"status": "error", "error": "auth"}, False
        vault.save_session(req["account"], req["china"], {"fixture": True})
        saved = True
    elif reminder and req["resume"]:
        assert vault.load_session(req["account"], req["china"]) == {"fixture": True}
        (root / "resumed").touch()
    elif not reminder:
        assert req["password"] == "mock-only-test-code"
    if reminder and (root / "expired").exists():
        return {"status": "error", "error": "auth"}, False
    if reminder and (root / "denied").exists():
        return {"status": "error", "error": "access"}, False
    if (root / "offline").exists():
        (root / "offline_attempt").touch()
        return {"status": "error", "error": "network"}, False
    kind = req["kind"]
    target = "云端清单" if reminder else "家庭日历"
    path = root / f"{kind}.json"
    if not path.exists():
        row = dict(title="手机提醒" if reminder else "手机日程", date=date.today().isoformat(),
                   time="" if reminder else "09:00", end="" if reminder else "10:00",
                   notes="手机端备注" if reminder else "手机原备注", priority=0, list=target,
                   done=False, ref=dict(id="a", version="1", target=kind))
        path.write_text(json.dumps([row]), "utf-8")
    items = json.loads(path.read_text("utf-8"))
    c = req["change"]
    if c:
        assert req["confirmed"] and c["target"] == kind
        if c["op"] == "urgent_on" and (root / "no_person").exists():
            return {"status": "error", "error": "urgent_identity"}, True
        if c["title"] == "批量提醒" and not (root / "attempted").exists():
            (root / "attempted").touch()
            return {"status":"error","error":"conflict"}, True
        if c["title"] == "待核对":
            assert not (root / "unknown_attempt").exists()
            (root / "unknown_attempt").touch()
            return {"status":"error","error":"unknown"}, False
        if c["op"] in ("create", "edit"):
            fields = {key: c[key] for key in ("title", "date", "time", "end", "notes")}
            fields["priority"] = int(c["priority"] or 0) if reminder else 0
            if reminder:
                fields.update(frequency=int(c["frequency"]), every=int(c["every"]),
                              rule_key="fake-rule-v1" if c["frequency"] != "0" else "")
        if c["op"] == "create":
            items.append(dict(**fields, list=target, done=False,
                              ref=dict(id="b", version="1", target=kind)))
        else:
            row = next(item for item in items if item["ref"]["id"] == c["id"])
            if reminder and c["op"]=="edit" and c["rule_key"] != row.get("rule_key", ""):
                return {"status": "error", "error": "conflict"}, reminder
            if c["version"] != row["ref"]["version"]:
                return {"status": "error", "error": "conflict"}, reminder
            if c["op"] == "delete":
                items.remove(row)
            elif c["op"] == "edit":
                row.update(fields)
            elif c["op"] == "rename":
                row["title"] = c["title"]
            elif c["op"] in ("urgent_on", "urgent_off"):
                assert reminder and not any(c[k] for k in ("title", "notes", "date", "time", "priority"))
                row["urgent"] = int(c["op"] == "urgent_on")
            else:
                assert reminder and c["op"] in ("complete", "reopen")
                row["done"] = c["op"] == "complete"
            row["ref"]["version"] = str(int(c["version"]) + 1)
        path.write_text(json.dumps(items), "utf-8")
    renamed = not reminder and (root / "renamed").exists()
    if renamed:
        target = "家庭安排"
    for item in items:
        item.update(source_id=kind+"-stable", list=target)
    sources = [dict(id=kind+"-stable", name=target, color="#B63970" if reminder else "#5471C2",
                    writable=True, default=True, target=kind)]
    targets = [dict(id=kind, name=target)]
    if reminder and (root / "ordered").exists():
        # An existing-item capability must never populate the create picker.
        sources[0].update(target="", writable=False, restriction="order", edit_target=kind)
        targets.clear()
        if (root / "linked").exists():
            items[0].pop("ref", None)
            items[0]["restriction"] = "parent"
        if (root / "mismatched").exists():
            items[0]["ref"]["target"] = "wrong-list"
    if not reminder:
        sources += [dict(id="shared", name="节假日", color="#667788", shared=True, writable=False),
                    dict(id="empty", name="项目", color="#238855", writable=True, target="project")]
        targets.append(dict(id="project", name="项目"))
        if renamed:
            sources.reverse()
            targets.reverse()
    if os.environ.get("ORCHARD_QA_PHASE") == "ai":
        # Put the writable destinations beyond both 50 and 100 sources.
        # Reorder after writes to exercise stable mapping across readbacks.
        prefix = [dict(id=f"{kind}-shared-{i}", name=f"只读分类 {i}", shared=True,
                       color="#667788", writable=False) for i in range(103)]
        sources = (sources + prefix) if c else (prefix + sources)
    return dict(status="ok", target="", targets=targets, sources=sources, items=items,
                verified=bool(c), saved=saved, sync_mode="full" if c else "delta"), True


login = None
for line in sys.stdin:
    login = handle(json.loads(line), login)
    if not login:
        break
