"""MailExporter MCP — local stdio server for AI control of exports and mail context."""

from __future__ import annotations

import email
import json
import os
import re
import socket
import subprocess
import sys
import time
from email.header import decode_header, make_header
from email.message import Message
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

# Repo root on PYTHONPATH / cwd
_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from engine.howto import DRAFTS_SUBDIR, HOW_TO_FILENAME, SENT_SUBDIR, sync_how_to_all, write_how_to  # noqa: E402
from engine.jobs import Job, default_jobs_path, load_jobs  # noqa: E402
from engine.project import LEGACY_HOWTO  # noqa: E402

mcp = FastMCP("mail-exporter")

_EXPORT_MARKER = ".exported-ids.json"


def _config_path() -> Path:
    env = os.environ.get("MAILEXPORTER_CONFIG", "").strip()
    return Path(env).expanduser() if env else default_jobs_path()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _job_output_dirs() -> list[Path]:
    return [
        Path(j.output_dir).expanduser().resolve()
        for j in load_jobs(_config_path()).jobs
        if j.output_dir
    ]


def _resolve_eml_path(
    *,
    path: str = "",
    job_name: str = "",
    filename: str = "",
) -> Path:
    """Resolve an .eml path that must live under a configured job outputDir."""
    if path.strip():
        eml = Path(path).expanduser().resolve()
        if eml.suffix.lower() != ".eml":
            raise ValueError("path must be a .eml file")
        allowed = _job_output_dirs()
        if not any(_is_within(eml, root) for root in allowed):
            raise ValueError(
                "path must be under a configured job outputDir "
                "(use job_name + filename, or a path inside an export folder)"
            )
        return eml

    if job_name.strip() and filename.strip():
        name = Path(filename).name
        if name != filename or "/" in filename or "\\" in filename:
            raise ValueError("filename must be a bare .eml name (no path separators)")
        if not name.lower().endswith(".eml"):
            raise ValueError("filename must end with .eml")
        job = _find_job(job_name=job_name)
        root = Path(job.output_dir).expanduser().resolve()
        eml = (root / name).resolve()
        if not _is_within(eml, root):
            raise ValueError("filename escapes the job outputDir")
        return eml

    raise ValueError("provide path, or job_name + filename")


def _assert_clearable_export_folder(folder: Path) -> None:
    """Refuse clear_target unless the folder looks like a MailExporter export dir."""
    folder = folder.expanduser().resolve()
    if not folder.is_dir():
        raise ValueError(f"folder missing: {folder}")
    marker = folder / _EXPORT_MARKER
    howto = folder / HOW_TO_FILENAME
    legacy = folder / LEGACY_HOWTO
    parent_howto = folder.parent / HOW_TO_FILENAME
    if (
        not marker.is_file()
        and not howto.is_file()
        and not legacy.is_file()
        and not parent_howto.is_file()
    ):
        raise ValueError(
            f"refusing to clear {folder}: not a MailExporter export folder "
            f"(missing {_EXPORT_MARKER} or {HOW_TO_FILENAME})"
        )
    # Also require it matches a configured job outputDir
    if not any(folder == root for root in _job_output_dirs()):
        raise ValueError(
            f"refusing to clear {folder}: not a configured job outputDir"
        )


_INSTALLED_ENGINE = Path(
    "/Applications/MailExporter.app/Contents/Resources/"
    "MailExporterEngine/MailExporterEngine"
)


def _find_engine() -> tuple[list[str], Path]:
    """Return (argv_prefix, cwd) for running the engine CLI.

    Frozen MCP (``MailExporterEngine mcp``) must invoke this same binary
    *without* ``-m engine``. That pair is a CPython interpreter option; the
    bundled CLI treats ``engine`` as the subcommand and argparse fails with
    ``invalid choice: 'engine'``.
    """
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable)
        return [str(exe)], exe.parent
    env = os.environ.get("MAILEXPORTER_ENGINE", "").strip()
    candidates: list[Path] = []
    if env:
        candidates.append(Path(env).expanduser())
    candidates.append(_INSTALLED_ENGINE)
    candidates.append(
        _REPO
        / "apps/MailExporter/MailExporter.app/Contents/Resources/"
        "MailExporterEngine/MailExporterEngine"
    )
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return [str(path)], path.parent
    return [sys.executable, "-m", "engine"], _REPO


def _run_engine(args: list[str]) -> dict[str, Any]:
    prefix, cwd = _find_engine()
    config = _config_path()
    # Bundled MailExporterEngine is the CLI. Never prefix args with "engine".
    cmd = prefix + ["--config", str(config), *args]
    env = os.environ.copy()
    # Prefer bundled rg when running via the app engine.
    rg = (
        _REPO
        / "apps/MailExporter/MailExporter.app/Contents/Resources/bin/rg"
    )
    if rg.is_file():
        env["MAILEXPORTER_RG"] = str(rg)
        env["PATH"] = f"{rg.parent}:{env.get('PATH', '')}"
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=env,
    )
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    json_line = ""
    for line in reversed(out.splitlines()):
        if line.startswith("{"):
            json_line = line
            break
    payload: dict[str, Any]
    if json_line:
        try:
            payload = json.loads(json_line)
        except json.JSONDecodeError:
            payload = {"raw": out, "ok": proc.returncode == 0}
    else:
        payload = {"raw": out or err, "ok": proc.returncode == 0}
    payload["_exit"] = proc.returncode
    if err and "error" not in payload:
        payload["_stderr"] = err
    return payload


_APP_SOCKET = Path.home() / "Library/Application Support/MailExporter/cmd.sock"
_APP_BUNDLE = Path("/Applications/MailExporter.app")


_BACKGROUND_LABEL = "com.dwkns.MailExporter.background"


def _start_app_in_background() -> None:
    """Start the app with no window. Prefer its LaunchAgent so launchd keeps it up."""
    kick = subprocess.run(
        ["/bin/launchctl", "kickstart", f"gui/{os.getuid()}/{_BACKGROUND_LABEL}"],
        check=False,
        capture_output=True,
    )
    if kick.returncode == 0:
        return
    # -g -j: no focus steal, no window.
    subprocess.run(
        ["/usr/bin/open", "-g", "-j", "-a", str(_APP_BUNDLE), "--args", "--background"],
        check=False,
    )


def _ask_app(req: dict[str, Any]) -> dict[str, Any]:
    """Ask the MailExporter app to do the work. This process does not read Mail."""

    def once() -> dict[str, Any]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(600)
            sock.connect(str(_APP_SOCKET))
            sock.sendall((json.dumps(req) + "\n").encode())
            buf = b""
            while b"\n" not in buf:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
        if not buf:
            return {"ok": False, "error": "MailExporter returned nothing"}
        payload = json.loads(buf.split(b"\n", 1)[0])
        if not isinstance(payload, dict):
            return {"ok": False, "error": "MailExporter returned a non-object"}
        return payload

    try:
        return once()
    except (FileNotFoundError, ConnectionRefusedError, OSError):
        if _APP_BUNDLE.is_dir():
            _start_app_in_background()
        for _ in range(40):
            time.sleep(0.25)
            try:
                return once()
            except (FileNotFoundError, ConnectionRefusedError, OSError):
                continue
        return {
            "ok": False,
            "error": "MailExporter is not running, so it could not read your mail.",
        }


def _call_export(
    *,
    job_name: str | None = None,
    job_id: str | None = None,
    force_full: bool | None = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Ask MailExporter.app to export. Do not read ~/Library/Mail in this process."""
    name = (job_name or "").strip()
    jid = (job_id or "").strip()
    if not name and not jid:
        return {"ok": False, "error": "provide job_name or job_id"}
    req: dict[str, Any] = {
        "cmd": "export",
        "config": str(_config_path()),
        "dryRun": dry_run,
        "forceFull": bool(force_full),
    }
    if jid:
        req["jobId"] = jid
    if name:
        req["jobName"] = name
    payload = _ask_app(req)
    if "exitCode" in payload and "_exit" not in payload:
        payload["_exit"] = payload["exitCode"]
    payload.setdefault("ok", payload.get("_exit", 0) == 0)
    return payload


def _find_job(*, job_id: str | None = None, job_name: str | None = None):
    jobs = load_jobs(_config_path()).jobs
    if job_id:
        for j in jobs:
            if j.id == job_id:
                return j
        raise ValueError(f"job id not found: {job_id}")
    if job_name:
        needle = job_name.lower().strip()
        for j in jobs:
            if j.name.lower() == needle:
                return j
        raise ValueError(f"job name not found: {job_name}")
    raise ValueError("provide job_id or job_name")


def _decode_hdr(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _body_text(msg: Message, limit: int = 120_000) -> str:
    texts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if "attachment" in disp.lower():
                continue
            if ctype == "text/plain":
                try:
                    texts.append(part.get_payload(decode=True).decode(
                        part.get_content_charset() or "utf-8", errors="replace"
                    ))
                except Exception:
                    continue
        if not texts:
            for part in msg.walk():
                if part.get_content_type() == "text/html":
                    try:
                        html = part.get_payload(decode=True).decode(
                            part.get_content_charset() or "utf-8", errors="replace"
                        )
                        texts.append(re.sub(r"<[^>]+>", " ", html))
                    except Exception:
                        continue
                    break
    else:
        try:
            texts.append(
                msg.get_payload(decode=True).decode(
                    msg.get_content_charset() or "utf-8", errors="replace"
                )
            )
        except Exception:
            texts.append(str(msg.get_payload()))
    body = "\n".join(texts).strip()
    if len(body) > limit:
        return body[:limit] + "\n…[truncated]"
    return body


@mcp.tool()
def list_jobs() -> str:
    """List MailExporter jobs (exports) and their folders.

    A job with a bad match is still listed. Its ``error`` names the job name,
    job id, config file, and condition. Other jobs still load.
    """
    path = _config_path()
    jobs = load_jobs(path).jobs
    rows = [_job_row(j) for j in jobs]
    return json.dumps({"config": str(path), "jobs": rows}, indent=2)


@mcp.tool()
def list_messages(job_name: str = "", job_id: str = "", limit: int = 100) -> str:
    """List exported .eml files for a job with From/Subject/Date/Message-ID.

    Newest filenames last. Threads are grouped by In-Reply-To / References.
    """
    job = _find_job(job_id=job_id or None, job_name=job_name or None)
    folder = Path(job.output_dir).expanduser()
    if not folder.is_dir():
        return json.dumps({"error": f"folder missing: {folder}", "job": job.name})
    files = sorted(folder.glob("*.eml"), key=lambda p: p.name)
    total = len(files)
    if limit > 0:
        files = files[-limit:]
    messages: list[dict[str, Any]] = []
    by_id: dict[str, str] = {}
    for path in files:
        try:
            raw = path.read_bytes()
            msg = email.message_from_bytes(raw)
        except Exception:
            messages.append({"filename": path.name, "path": str(path), "error": "unreadable"})
            continue
        mid = (msg.get("Message-ID") or msg.get("Message-Id") or "").strip()
        in_reply = (msg.get("In-Reply-To") or "").strip()
        refs = (msg.get("References") or "").strip()
        row = {
            "filename": path.name,
            "path": str(path),
            "from": _decode_hdr(msg.get("From")),
            "subject": _decode_hdr(msg.get("Subject")),
            "date": msg.get("Date") or "",
            "messageId": mid,
            "inReplyTo": in_reply,
            "references": refs,
        }
        messages.append(row)
        if mid:
            by_id[mid.strip().lower()] = path.name

    threads: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in messages:
        key = row.get("filename") or ""
        if key in seen:
            continue
        root = (row.get("inReplyTo") or "").strip().lower()
        group = [row]
        seen.add(key)
        if root:
            for other in messages:
                oname = other.get("filename") or ""
                if oname in seen:
                    continue
                omid = (other.get("messageId") or "").strip().lower()
                oin = (other.get("inReplyTo") or "").strip().lower()
                oref = (other.get("references") or "").lower()
                if omid == root or oin == root or (root and root in oref):
                    group.append(other)
                    seen.add(oname)
        threads.append(
            {
                "root": row.get("inReplyTo") or row.get("messageId") or key,
                "messages": [
                    {"filename": m.get("filename"), "subject": m.get("subject"), "messageId": m.get("messageId")}
                    for m in group
                ],
            }
        )
    return json.dumps(
        {
            "job": job.name,
            "jobId": job.id,
            "outputDir": str(folder),
            "count": total,
            "messages": messages,
            "threads": threads,
        },
        indent=2,
    )


@mcp.tool()
def read_message(path: str = "", job_name: str = "", filename: str = "") -> str:
    """Read headers and body text from one exported .eml.

    Prefer job_name + filename. A raw path is allowed only if it resolves under
    a configured job outputDir and ends with .eml.
    """
    try:
        eml = _resolve_eml_path(path=path, job_name=job_name, filename=filename)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    if not eml.is_file():
        return json.dumps({"error": f"file not found: {eml}"})
    raw = eml.read_bytes()
    msg = email.message_from_bytes(raw)
    return json.dumps(
        {
            "path": str(eml),
            "from": _decode_hdr(msg.get("From")),
            "to": _decode_hdr(msg.get("To")),
            "cc": _decode_hdr(msg.get("Cc")),
            "subject": _decode_hdr(msg.get("Subject")),
            "date": msg.get("Date") or "",
            "messageId": msg.get("Message-ID") or msg.get("Message-Id") or "",
            "inReplyTo": msg.get("In-Reply-To") or "",
            "references": msg.get("References") or "",
            "body": _body_text(msg),
        },
        indent=2,
    )


@mcp.tool()
def compose_draft(path: str = "", markdown: str = "") -> str:
    """Open a Mail draft from a Markdown email file (or inline markdown). Never sends.

    Front-matter: To/Cc/Bcc/Subject/From/In-Reply-To/Reply/Attach/Format.
    Attach: stays inside the project folder. Prefer ``Documents/…`` from the
    project root; a file next to the ``.md`` in ``Drafts/`` also works. List
    several with comma+space (``a.pdf, b.pdf``). Absolute paths are allowed
    only under the project; ``..`` / ``~/`` that escape it are refused.
    After the draft is in Mail, the result includes ``attached`` vs
    ``requested`` and is not OK if they differ.
    Upload uses IMAP for iCloud (``imap.mail.me.com``, keychain item
    ``MailExporter iCloud IMAP``) and for Gmail (``imap.gmail.com``, keychain
    item ``MailExporter Gmail IMAP``) when that item exists and TLS succeeds
    within 3 seconds. If the item is missing, TLS fails within 3 seconds, or
    the account is neither iCloud nor Gmail, the app imports a mailbox and
    moves the message into Drafts. That import leaves an empty Import or
    Import-N mailbox until the user deletes it in Mail.
    """
    if path:
        md_path = Path(path).expanduser()
        if not md_path.is_file():
            return json.dumps({"error": f"file not found: {md_path}"})
        req: dict[str, Any] = {"cmd": "compose", "path": str(md_path)}
    elif markdown.strip():
        req = {"cmd": "compose", "markdown": markdown}
    else:
        return json.dumps({"error": "provide path or markdown"})
    return json.dumps(_ask_app(req), indent=2)


@mcp.tool()
def check_matches(
    job_name: str | None = None,
    job_id: str | None = None,
) -> str:
    """Dry-run: count how many Apple Mail messages currently match a job.

    Pass ``job_name`` (or ``job_id``). Other arguments are optional.
    A job with an empty saved condition returns ``error`` and does not stop
    other jobs. ``list_messages``, ``list_drafts``, and ``read_message`` do
    not need a valid match.
    """
    return json.dumps(
        _call_export(job_name=job_name, job_id=job_id, dry_run=True),
        indent=2,
    )


@mcp.tool()
def export_job(
    job_name: str | None = None,
    job_id: str | None = None,
    force_full: bool | None = False,
) -> str:
    """Export matching messages from Apple Mail into the job's folder.

    Pass ``job_name`` (or ``job_id``). Incremental unless ``force_full`` is true.
    ``job_id`` and ``force_full`` may be omitted.
    """
    payload = _call_export(
        job_name=job_name,
        job_id=job_id,
        force_full=force_full,
        dry_run=False,
    )
    if payload.get("ok"):
        try:
            job = _find_job(job_id=job_id or None, job_name=job_name or None)
            write_how_to(Path(job.output_dir), mailbox_name=job.name)
        except Exception:
            pass
    return json.dumps(payload, indent=2)


@mcp.tool()
def clear_target(job_name: str = "", job_id: str = "") -> str:
    """Delete all .eml files and .exported-ids.json in a job's export folder.

    Only runs when the folder is a configured job outputDir and contains
    MailExporter markers (how_to_use.md or .exported-ids.json).
    """
    try:
        job = _find_job(job_id=job_id or None, job_name=job_name or None)
        folder = Path(job.output_dir).expanduser()
        _assert_clearable_export_folder(folder)
    except ValueError as exc:
        return json.dumps({"error": str(exc), "ok": False})
    removed = 0
    for p in folder.glob("*.eml"):
        p.unlink(missing_ok=True)
        removed += 1
    state = folder / _EXPORT_MARKER
    if state.is_file():
        state.unlink()
    write_how_to(folder, mailbox_name=job.name)
    return json.dumps(
        {
            "ok": True,
            "job": job.name,
            "outputDir": str(folder),
            "removedEml": removed,
        },
        indent=2,
    )


@mcp.tool()
def write_howto(job_name: str = "", job_id: str = "") -> str:
    """Create or refresh `how_to_use.md`. With no job, rewrite every project folder."""
    if not job_name.strip() and not job_id.strip():
        jobs = load_jobs(_config_path()).jobs
        paths = sync_how_to_all(jobs)
        return json.dumps(
            {
                "ok": True,
                "wrote": [str(p) for p in paths],
                "count": len(paths),
            },
            indent=2,
        )
    job = _find_job(job_id=job_id or None, job_name=job_name or None)
    path = write_how_to(Path(job.output_dir), mailbox_name=job.name)
    return json.dumps({"wrote": str(path), "job": job.name}, indent=2)


def _job_row(j: Job) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": j.id,
        "name": j.name,
        "outputDir": j.output_dir,
        "includeSent": j.include_sent,
        "includeBin": j.include_bin,
        "includeThread": j.include_thread,
    }
    if j.project_dir:
        row["projectDir"] = j.project_dir
    if j.error:
        row["error"] = j.error
    return row


@mcp.tool()
def list_drafts(job_name: str = "", job_id: str = "") -> str:
    """List Markdown files in a job's Drafts/ and Sent/ folders."""
    job = _find_job(job_id=job_id or None, job_name=job_name or None)
    folder = Path(job.output_dir).expanduser()
    drafts = folder / DRAFTS_SUBDIR
    sent = folder / SENT_SUBDIR

    def _md(root: Path) -> list[dict[str, str]]:
        if not root.is_dir():
            return []
        rows = []
        for p in sorted(root.glob("*.md"), key=lambda x: x.name):
            rows.append({"filename": p.name, "path": str(p)})
        return rows

    return json.dumps(
        {
            "job": job.name,
            "jobId": job.id,
            "outputDir": str(folder),
            "drafts": _md(drafts),
            "sent": _md(sent),
        },
        indent=2,
    )


def _match_row(job: Job) -> dict[str, Any]:
    match: Any = job.match.to_dict()
    source = getattr(job, "source", None)
    err = str(getattr(job, "error", "") or "")
    if err and isinstance(source, dict) and isinstance(source.get("match"), dict):
        match = source["match"]
    row: dict[str, Any] = {
        "id": job.id,
        "name": job.name,
        "outputDir": job.output_dir,
        "match": match,
    }
    if err:
        row["error"] = err
    return row


@mcp.tool()
def list_match_rules(job_name: str = "", job_id: str = "") -> str:
    """List match rules for one job, or for every job when no name or id is given.

    Does not export mail and does not send mail.
    """
    if not job_name.strip() and not job_id.strip():
        jobs = load_jobs(_config_path()).jobs
        return json.dumps({"jobs": [_match_row(j) for j in jobs]}, indent=2)
    try:
        job = _find_job(job_id=job_id or None, job_name=job_name or None)
    except ValueError as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    return json.dumps(_match_row(job), indent=2)


@mcp.tool()
def edit_match_rules(job_name: str = "", job_id: str = "", match_json: str = "") -> str:
    """Replace one job's match rules. Each change is written to Email/logs/.

    ``match_json`` is a MatchSpec object. This does not export, does not send,
    and does not pass ``force_full``. It does not modify Email/Drafts or Email/Sent.
    An empty condition row is refused.
    """
    if not job_name.strip() and not job_id.strip():
        return json.dumps({"ok": False, "error": "provide job_name or job_id"})
    if not match_json.strip():
        return json.dumps({"ok": False, "error": "match_json required"})
    try:
        parsed = json.loads(match_json)
    except json.JSONDecodeError as exc:
        return json.dumps({"ok": False, "error": f"match_json: {exc}"})
    if not isinstance(parsed, dict):
        return json.dumps({"ok": False, "error": "match_json must be an object"})
    from engine.criteria import parse_match

    try:
        parse_match(parsed, strict=True)
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    req: dict[str, Any] = {
        "cmd": "edit-job",
        "config": str(_config_path()),
        "jobName": job_name,
        "jobId": job_id,
        "match": parsed,
    }
    return json.dumps(_ask_app(req), indent=2)


@mcp.tool()
def create_job(
    name: str,
    output_dir: str,
    match_json: str = "",
    include_sent: bool = True,
    include_bin: bool = False,
    include_thread: bool = False,
) -> str:
    """Create a MailExporter job. match_json is a MatchSpec object (same shape as jobs.json).

    An empty condition row is refused. The error names that condition.
    """
    name = name.strip()
    output_dir = output_dir.strip()
    if not name:
        return json.dumps({"ok": False, "error": "name required"})
    if not output_dir:
        return json.dumps({"ok": False, "error": "output_dir required"})
    raw_match: dict[str, Any] | None
    if match_json.strip():
        try:
            parsed = json.loads(match_json)
        except json.JSONDecodeError as exc:
            return json.dumps({"ok": False, "error": f"match_json: {exc}"})
        if not isinstance(parsed, dict):
            return json.dumps({"ok": False, "error": "match_json must be an object"})
        raw_match = parsed
    else:
        raw_match = None
    req: dict[str, Any] = {
        "cmd": "create-job",
        "config": str(_config_path()),
        "name": name,
        "outputDir": output_dir,
        "includeSent": include_sent,
        "includeBin": include_bin,
        "includeThread": include_thread,
    }
    if raw_match is not None:
        req["match"] = raw_match
    return json.dumps(_ask_app(req), indent=2)


@mcp.tool()
def edit_job(
    job_name: str = "",
    job_id: str = "",
    name: str = "",
    output_dir: str = "",
    match_json: str = "",
    include_sent: str = "",
    include_bin: str = "",
    include_thread: str = "",
) -> str:
    """Update an existing job. Empty strings leave that field unchanged.

    An empty condition row is refused. The error names that condition.
    """
    if match_json.strip():
        try:
            parsed = json.loads(match_json)
        except json.JSONDecodeError as exc:
            return json.dumps({"ok": False, "error": str(exc)})
        if not isinstance(parsed, dict):
            return json.dumps({"ok": False, "error": "match_json must be an object"})
    req: dict[str, Any] = {
        "cmd": "edit-job",
        "config": str(_config_path()),
        "jobName": job_name,
        "jobId": job_id,
        "name": name,
        "outputDir": output_dir,
        "includeSent": include_sent,
        "includeBin": include_bin,
        "includeThread": include_thread,
    }
    if match_json.strip():
        req["match"] = json.loads(match_json)
    return json.dumps(_ask_app(req), indent=2)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
