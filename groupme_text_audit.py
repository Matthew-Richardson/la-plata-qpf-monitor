"""Public audit of forecast-bot text only; never record credentials or attachments."""
import json
import os
from pathlib import Path


def audit_path():
    value = os.getenv("GROUPME_TEXT_AUDIT")
    return Path(value) if value else None


def write_audit(path, record):
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pending.replace(path)


def initialize():
    path = audit_path()
    if path is None:
        return
    server = os.environ["GITHUB_SERVER_URL"]
    repo = os.environ["GITHUB_REPOSITORY"]
    run_id = os.environ["GITHUB_RUN_ID"]
    write_audit(path, {
        "run_url": f"{server}/{repo}/actions/runs/{run_id}",
        "run_attempt": int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")),
        "commit": os.environ["GITHUB_SHA"],
        "messages": [],
    })


def audit_send(kind, text, send):
    """Record each attempted post in order; HTTP acceptance is not visibility."""
    path = audit_path()
    if path is None:
        return send()
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if (record.get("commit") != os.environ.get("GITHUB_SHA")
                or record.get("run_attempt") != int(os.environ.get("GITHUB_RUN_ATTEMPT", "1"))
                or not record.get("run_url", "").endswith("/runs/" + os.environ["GITHUB_RUN_ID"])):
            raise ValueError("audit belongs to another run")
        entry = {"kind": kind, "text": text, "status": "outcome_unknown"}
        record["messages"].append(entry)
        write_audit(path, record)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        print("::warning::GroupMe audit unavailable; continuing without a receipt.")
        return send()
    # If the request errors, its outcome may be ambiguous. Never record an
    # exception body, which could include credentials or a private URL.
    response = send()
    entry["http_status"] = response.status_code
    entry["status"] = "accepted" if 200 <= response.status_code < 300 else "not_accepted"
    try:
        write_audit(path, record)
    except OSError:
        print("::warning::GroupMe audit could not record the HTTP result.")
    return response


if __name__ == "__main__":
    initialize()
