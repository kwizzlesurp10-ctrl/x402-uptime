#!/usr/bin/env python3
"""x402 public uptime checker. No secrets; only public URLs."""

from __future__ import annotations

import argparse
import base64
import html
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
CT = ZoneInfo("America/Chicago")
EXPECTED_DEFAULT = "0x0d25A44f74868eCE53B305C97139CF4B62963410"
ASSIGNEE = "kwizzlesurp10-ctrl"
LABEL = "outage"
USER_AGENT = "x402-uptime/1.0 (+https://github.com/kwizzlesurp10-ctrl/x402-uptime)"
COMMENT_COOLDOWN = timedelta(hours=1)


def now_ct() -> datetime:
    return datetime.now(CT)


def fmt_ct(dt: datetime | None = None) -> str:
    dt = dt or now_ct()
    # CST/CDT short label
    return dt.strftime("%Y-%m-%d %I:%M %p %Z")


def load_config() -> dict[str, Any]:
    with open(ROOT / "apps.json", encoding="utf-8") as f:
        return json.load(f)


def apply_overrides(config: dict[str, Any], overrides: list[str]) -> None:
    """overrides are 'app_id=url' and replace that app's first health URL."""
    by_id = {app["id"]: app for app in config["apps"]}
    extra = os.environ.get("X402_UPTIME_OVERRIDE", "").strip()
    items = list(overrides)
    if extra:
        items.append(extra)
    for item in items:
        if not item or "=" not in item:
            raise SystemExit(f"Override must be app_id=url, got {item!r}")
        app_id, url = item.split("=", 1)
        app_id, url = app_id.strip(), url.strip()
        if app_id not in by_id:
            raise SystemExit(f"Unknown app id in override: {app_id}")
        health = by_id[app_id].setdefault("health", [])
        if health:
            health[0] = {**health[0], "url": url}
        else:
            health.append({"url": url, "method": "GET"})


def find_paytos(obj: Any) -> list[str]:
    found: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if str(key).lower() == "payto" and isinstance(value, str):
                found.append(value)
            else:
                found.extend(find_paytos(value))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(find_paytos(item))
    return found


def try_decode_payment_blob(raw: str) -> Any | None:
    text = raw.strip()
    if not text:
        return None
    # Raw JSON
    if text[:1] in "{[":
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    # Base64 JSON (PAYMENT-REQUIRED header)
    pad = "=" * (-len(text) % 4)
    try:
        decoded = base64.b64decode(text + pad, validate=False)
        return json.loads(decoded.decode("utf-8"))
    except Exception:
        return None


def collect_paytos(headers: dict[str, str], body: bytes) -> list[str]:
    paytos: list[str] = []
    for key, value in headers.items():
        if key.lower() in {"payment-required", "x-payment-required"}:
            parsed = try_decode_payment_blob(value)
            if parsed is not None:
                paytos.extend(find_paytos(parsed))
    if body:
        parsed = try_decode_payment_blob(body.decode("utf-8", errors="replace"))
        if parsed is not None:
            paytos.extend(find_paytos(parsed))
    return paytos


def http_request(method: str, url: str, body_obj: Any | None, timeout: int) -> dict[str, Any]:
    data = None
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json, */*"}
    if body_obj is not None or method.upper() not in {"GET", "HEAD"}:
        data = json.dumps(body_obj if body_obj is not None else {}).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method.upper(), headers=headers)
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            elapsed = time.monotonic() - started
            return {
                "ok_transport": True,
                "status": int(resp.status),
                "headers": {k: v for k, v in resp.headers.items()},
                "body": raw,
                "elapsed_s": round(elapsed, 3),
                "error": None,
            }
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        elapsed = time.monotonic() - started
        return {
            "ok_transport": True,
            "status": int(exc.code),
            "headers": {k: v for k, v in exc.headers.items()},
            "body": raw,
            "elapsed_s": round(elapsed, 3),
            "error": None,
        }
    except Exception as exc:
        elapsed = time.monotonic() - started
        return {
            "ok_transport": False,
            "status": None,
            "headers": {},
            "body": b"",
            "elapsed_s": round(elapsed, 3),
            "error": f"{type(exc).__name__}: {exc}",
        }


def evaluate_health(check: dict[str, Any], result: dict[str, Any]) -> str | None:
    if not result["ok_transport"]:
        return f"request failed: {result['error']}"
    status = result["status"]
    if status != 200:
        return f"expected HTTP 200, got {status}"
    required = check.get("require_json")
    if required:
        try:
            payload = json.loads(result["body"].decode("utf-8"))
        except Exception:
            return "health response was not valid JSON"
        if not isinstance(payload, dict):
            return "health JSON was not an object"
        for key, expected in required.items():
            actual = payload.get(key)
            if actual != expected:
                return f"health JSON field {key!r} was {actual!r}, expected {expected!r}"
    return None


def evaluate_paid(result: dict[str, Any], expected_pay_to: str) -> str | None:
    if not result["ok_transport"]:
        return f"request failed: {result['error']}"
    status = result["status"]
    if status == 200:
        return "paid route returned HTTP 200 without payment (free data)"
    if status != 402:
        return f"expected HTTP 402, got {status}"
    paytos = collect_paytos(result["headers"], result["body"])
    expected = expected_pay_to.lower()
    if not paytos:
        return "402 response did not include a payTo address"
    if not any(p.lower() == expected for p in paytos):
        unique = ", ".join(dict.fromkeys(paytos))
        return f"402 payTo was {unique}, expected {expected_pay_to}"
    return None


def run_one(kind: str, app_id: str, check: dict[str, Any], expected_pay_to: str, timeout: int) -> dict[str, Any]:
    method = check.get("method") or "GET"
    url = check["url"]
    body = check.get("body") if "body" in check else None
    result = http_request(method, url, body, timeout)
    if kind == "health":
        error = evaluate_health(check, result)
    else:
        error = evaluate_paid(result, expected_pay_to)
    return {
        "app_id": app_id,
        "kind": kind,
        "method": method.upper(),
        "url": url,
        "status": result["status"],
        "elapsed_s": result["elapsed_s"],
        "error": error,
        "ok": error is None,
    }


def retry_failures(
    results: list[dict[str, Any]],
    checks_by_key: dict[tuple[str, str, str], dict[str, Any]],
    expected_pay_to: str,
    timeout: int,
    delay: int,
) -> list[dict[str, Any]]:
    failed = [r for r in results if not r["ok"]]
    if not failed:
        return results
    print(f"Retrying {len(failed)} failed check(s) after {delay}s...")
    time.sleep(delay)
    retried: list[dict[str, Any]] = []
    for item in results:
        if item["ok"]:
            retried.append(item)
            continue
        key = (item["app_id"], item["kind"], item["url"])
        check = checks_by_key[key]
        second = run_one(item["kind"], item["app_id"], check, expected_pay_to, timeout)
        second["retried"] = True
        if second["ok"]:
            print(f"  recovered on retry: {item['app_id']} {item['kind']} {item['url']}")
        else:
            print(f"  still failing: {item['app_id']} {item['kind']} {item['url']}: {second['error']}")
        retried.append(second)
    return retried


def summarize_app(app_id: str, results: list[dict[str, Any]]) -> dict[str, Any]:
    items = [r for r in results if r["app_id"] == app_id]
    failures = [r for r in items if not r["ok"]]
    return {"id": app_id, "ok": not failures, "checks": items, "failures": failures}


def format_failures(failures: list[dict[str, Any]]) -> str:
    lines = []
    for item in failures:
        status = item["status"] if item["status"] is not None else "no response"
        lines.append(
            f"- {item['kind']} {item['method']} {item['url']} → {status} "
            f"({item['elapsed_s']}s): {item['error']}"
        )
    return "\n".join(lines)


def workflow_run_url() -> str | None:
    server = os.environ.get("GITHUB_SERVER_URL")
    repo = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return None


def issue_title(app_id: str) -> str:
    return f"DOWN: {app_id}"


def dry_run() -> bool:
    return os.environ.get("X402_UPTIME_DRY_RUN", "").strip() in {"1", "true", "yes", "TRUE"}


def parse_github_repo(value: str) -> str:
    text = value.strip()
    if not text:
        raise RuntimeError("Empty GitHub repository reference")
    path = ""
    if "://" in text:
        parsed = urllib.parse.urlparse(text)
        path = parsed.path.strip("/")
    elif ":" in text and "@" in text.split(":", 1)[0]:
        path = text.split(":", 1)[1].strip("/")
    else:
        path = text.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    path = path.strip("/")
    parts = [p for p in path.split("/") if p]
    if len(parts) != 2:
        raise RuntimeError(f"Could not resolve owner/repo from {value!r}")
    return f"{parts[0]}/{parts[1]}"


def resolve_repo() -> str:
    env_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if env_repo:
        return parse_github_repo(env_repo)
    proc = subprocess.run(
        ["git", "config", "--get", "remote.origin.url"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return parse_github_repo(proc.stdout.strip())
    err = (proc.stderr or "").strip()
    detail = f": {err}" if err else ""
    raise RuntimeError(f"Could not determine GitHub repository from GITHUB_REPOSITORY or git remote{detail}")


def summarize_gh_error(err: str, limit: int = 400) -> str:
    text = err.strip()
    if not text:
        return "unknown error"
    lower = text.lower()
    html_idx = -1
    for marker in ("<!doctype", "<html"):
        pos = lower.find(marker)
        if pos != -1 and (html_idx == -1 or pos < html_idx):
            html_idx = pos
    if html_idx != -1:
        prefix = text[:html_idx].strip()
        prefix = re.sub(r'(?i)\bbody:\s*["\']?$', "", prefix).strip()
        title_match = re.search(r"(?is)<title[^>]*>(.*?)</title>", text[html_idx:])
        title = ""
        if title_match:
            title = re.sub(r"\s+", " ", html.unescape(title_match.group(1))).strip()
        note = f"[HTML body omitted ({len(text)} chars)"
        if title:
            note += f"; title: {title}"
        note += "]"
        combined = f"{prefix} {note}".strip() if prefix else note
        if len(combined) > limit:
            return combined[: limit - 3] + "..."
        return combined
    collapsed = re.sub(r"\s+", " ", text)
    if len(collapsed) > limit:
        return collapsed[:limit] + f"... (truncated, {len(text)} chars total)"
    return collapsed


def is_transient_gh_error(err: str) -> bool:
    text = err.strip()
    if not text:
        return False
    lower = text.lower()
    status_prefix = re.split(r"(?i)(?:\bbody:\s*|<!doctype|<html)", text, maxsplit=1)[0]
    prefix_lower = status_prefix.lower()

    if "rate limit" in lower or "too many requests" in lower or re.search(r"\b429\b", prefix_lower):
        return True
    if re.search(r"\b(?:400|401|403|404|422)\b", prefix_lower):
        return False
    if re.search(r"\b(?:500|502|503|504)\b", prefix_lower):
        return True

    transient_phrases = (
        "gateway timeout",
        "bad gateway",
        "service unavailable",
        "unicorn!",
        "connection reset",
        "timed out",
        "tls handshake",
        "temporary failure",
        "i/o timeout",
        "context deadline exceeded",
    )
    if any(phrase in lower for phrase in transient_phrases):
        return True
    if re.search(r"\beof\b", lower):
        return True
    return False


def is_not_found_error(err: str) -> bool:
    lower = err.lower()
    return bool(re.search(r"\b404\b", lower) or "not found" in lower)


def gh(
    args: list[str],
    check: bool = True,
    timeout: int = 30,
    max_attempts: int = 4,
) -> subprocess.CompletedProcess[str]:
    attempts = max(1, max_attempts)
    for attempt in range(1, attempts + 1):
        try:
            proc = subprocess.run(
                ["gh", *args],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            err = f"timed out after {timeout}s"
            if attempt < attempts:
                delay = (2 ** attempt) + random.uniform(0.0, 0.5)
                print(
                    f"gh timed out (attempt {attempt}/{attempts}), retrying in {delay:.1f}s",
                    file=sys.stderr,
                )
                time.sleep(delay)
                continue
            if check:
                raise RuntimeError(f"gh {' '.join(args)} failed (timeout): {err}") from exc
            out = exc.stdout if isinstance(exc.stdout, str) else ""
            return subprocess.CompletedProcess(["gh", *args], returncode=124, stdout=out, stderr=err)

        if proc.returncode == 0:
            return proc

        err = (proc.stderr or proc.stdout or "").strip()
        if attempt < attempts and is_transient_gh_error(err):
            delay = (2 ** attempt) + random.uniform(0.0, 0.5)
            print(
                f"gh transient failure (attempt {attempt}/{attempts}), retrying in {delay:.1f}s: "
                f"{summarize_gh_error(err)}",
                file=sys.stderr,
            )
            time.sleep(delay)
            continue

        if check:
            # Never print environment or tokens; stderr from gh is usually safe.
            raise RuntimeError(f"gh {' '.join(args)} failed ({proc.returncode}): {summarize_gh_error(err)}")
        return proc

    raise AssertionError("unreachable")


def decode_paginated_json_array(raw: str) -> list[Any]:
    text = raw.strip()
    if not text:
        return []
    decoder = json.JSONDecoder()
    items: list[Any] = []
    idx = 0
    length = len(text)
    while idx < length:
        while idx < length and text[idx].isspace():
            idx += 1
        if idx >= length:
            break
        obj, next_idx = decoder.raw_decode(text, idx)
        if isinstance(obj, list):
            items.extend(obj)
        else:
            items.append(obj)
        idx = next_idx
    return items


def ensure_label() -> None:
    repo = resolve_repo()
    quoted_label = urllib.parse.quote(LABEL, safe="")
    endpoint = f"/repos/{repo}/labels/{quoted_label}"
    proc = gh(["api", endpoint], check=False)
    if proc.returncode == 0:
        return
    err = (proc.stderr or proc.stdout or "").strip()
    if is_not_found_error(err):
        gh(
            [
                "api",
                "--method",
                "POST",
                f"/repos/{repo}/labels",
                "-f",
                f"name={LABEL}",
                "-f",
                "color=B60205",
                "-f",
                "description=An x402 app failed a health or unpaid payment check",
            ]
        )
        return
    raise RuntimeError(f"gh api {endpoint} failed ({proc.returncode}): {summarize_gh_error(err)}")


def list_open_outage_issues() -> list[dict[str, Any]]:
    repo = resolve_repo()
    quoted_label = urllib.parse.quote(LABEL, safe="")
    proc = gh(
        [
            "api",
            f"/repos/{repo}/issues?labels={quoted_label}&state=open&per_page=100",
            "--paginate",
        ]
    )
    items = decode_paginated_json_array(proc.stdout or "")
    issues: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict) or "pull_request" in item:
            continue
        issues.append(
            {
                "number": item["number"],
                "title": item["title"],
                "createdAt": item.get("created_at"),
                "updatedAt": item.get("updated_at"),
                "assignees": [
                    {"login": a["login"]}
                    for a in (item.get("assignees") or [])
                    if isinstance(a, dict) and a.get("login")
                ],
                "comments_count": int(item.get("comments") or 0),
            }
        )
    return issues


def parse_github_time(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def last_issue_activity(issue: dict[str, Any]) -> datetime | None:
    times = [
        parse_github_time(issue.get("createdAt") or issue.get("created_at")),
        parse_github_time(issue.get("updatedAt") or issue.get("updated_at")),
    ]
    if issue.get("comments_count") != 0:
        repo = resolve_repo()
        number = issue["number"]
        proc = gh(
            ["api", f"/repos/{repo}/issues/{number}/comments?per_page=100", "--paginate"],
            check=False,
        )
        if proc.returncode == 0:
            for comment in decode_paginated_json_array(proc.stdout or ""):
                if isinstance(comment, dict):
                    times.append(parse_github_time(comment.get("created_at") or comment.get("createdAt")))
    valid = [t for t in times if t is not None]
    return max(valid) if valid else None


def issue_body(app: dict[str, Any], recovered: bool = False) -> str:
    run = workflow_run_url()
    when = fmt_ct()
    lines = [
        f"{'Recovered' if recovered else 'Outage detected'} at {when} (America/Chicago).",
        "",
    ]
    if not recovered:
        lines.append("Failed checks:")
        lines.append(format_failures(app["failures"]))
        lines.append("")
        lines.append(
            "A paid route returning 200 without payment is treated as a leak. "
            "Expected payTo is 0x0d25A44f74868eCE53B305C97139CF4B62963410."
        )
    else:
        lines.append("All health and unpaid payment checks for this app passed on the latest run.")
    if run:
        lines.extend(["", f"Workflow run: {run}"])
    return "\n".join(lines) + "\n"


def alert(apps: list[dict[str, Any]], do_dry_run: bool) -> None:
    if do_dry_run:
        for app in apps:
            title = issue_title(app["id"])
            if app["ok"]:
                print(f"DRY RUN: {app['id']} is healthy; would close any open '{title}' issue")
            else:
                print(f"DRY RUN: would open or update issue '{title}' assigned to {ASSIGNEE} with label '{LABEL}'")
                print(issue_body(app))
        return

    open_issues = list_open_outage_issues()
    by_title = {item["title"]: item for item in open_issues}
    label_ensured = False

    for app in apps:
        title = issue_title(app["id"])
        existing = by_title.get(title)
        if not app["ok"]:
            if existing is None:
                if not label_ensured:
                    ensure_label()
                    label_ensured = True
                print(f"Opening issue {title!r}")
                gh(
                    [
                        "issue",
                        "create",
                        "--title",
                        title,
                        "--label",
                        LABEL,
                        "--assignee",
                        ASSIGNEE,
                        "--body",
                        issue_body(app),
                    ]
                )
            else:
                last = last_issue_activity(existing)
                if last is None or (datetime.now(timezone.utc) - last.astimezone(timezone.utc)) >= COMMENT_COOLDOWN:
                    print(f"Commenting on existing issue #{existing['number']} ({title})")
                    gh(["issue", "comment", str(existing["number"]), "--body", issue_body(app)])
                else:
                    print(
                        f"Issue #{existing['number']} ({title}) already updated within an hour; skipping comment"
                    )
                assignees = [a.get("login") for a in existing.get("assignees") or []]
                if ASSIGNEE not in assignees:
                    gh(["issue", "edit", str(existing["number"]), "--add-assignee", ASSIGNEE])
        elif existing is not None:
            print(f"Closing recovered issue #{existing['number']} ({title})")
            gh(
                [
                    "issue",
                    "close",
                    str(existing["number"]),
                    "--comment",
                    issue_body(app, recovered=True),
                ]
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="Check x402 app health and unpaid 402 payTo")
    parser.add_argument("--dry-run", action="store_true", help="Do not create or update GitHub issues")
    parser.add_argument(
        "--override",
        action="append",
        default=[],
        help="Replace an app's first health URL, e.g. landing=http://127.0.0.1:1/",
    )
    args = parser.parse_args()
    config = load_config()
    if args.override or os.environ.get("X402_UPTIME_OVERRIDE"):
        apply_overrides(config, args.override)

    expected = config.get("expected_pay_to") or EXPECTED_DEFAULT
    timeout = int(config.get("timeout_seconds") or 20)
    delay = int(config.get("retry_delay_seconds") or 30)
    do_dry = bool(args.dry_run or dry_run())

    checks_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    first_pass: list[dict[str, Any]] = []
    print(f"x402-uptime check starting at {fmt_ct()} (America/Chicago)")
    if do_dry:
        print("Dry run: issues will not be created or updated")

    for app in config["apps"]:
        app_id = app["id"]
        for kind in ("health", "paid"):
            for check in app.get(kind) or []:
                checks_by_key[(app_id, kind, check["url"])] = check
                result = run_one(kind, app_id, check, expected, timeout)
                mark = "ok" if result["ok"] else "FAIL"
                status = result["status"] if result["status"] is not None else "err"
                print(f"  [{mark}] {app_id} {kind} {result['method']} {result['url']} → {status} ({result['elapsed_s']}s)")
                if result["error"]:
                    print(f"         {result['error']}")
                first_pass.append(result)

    results = retry_failures(first_pass, checks_by_key, expected, timeout, delay)
    app_summaries = [summarize_app(app["id"], results) for app in config["apps"]]
    alert(app_summaries, do_dry)

    failing = [a for a in app_summaries if not a["ok"]]
    if failing:
        print("Failed apps: " + ", ".join(a["id"] for a in failing))
        return 1
    print("All apps healthy")
    return 0


if __name__ == "__main__":
    sys.exit(main())
