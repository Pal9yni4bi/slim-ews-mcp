"""MCP tool implementations.

Safety invariants, enforced in code (not configurable):
- reply/forward/move/delete are two-step: with confirm=False (the default)
  they only return a preview and never touch the mailbox; the actual send/
  move/delete code is unreachable unless confirm=True is passed explicitly.
- delete is always a soft delete (move to Deleted Items), never a hard delete.
- logs contain operation metadata only - never bodies, subjects or credentials.

EWS_MODE narrows what the server can do at all (see config.VALID_MODES):
"draft" replaces every send with saving to Drafts, "read" registers only the
read-only tools. Both are client-side restrictions - they bound what this
server (and the model driving it) can do, not what the credentials allow.
For a boundary the mailbox owner cannot cross, restrict the account
server-side instead (see README).
"""

from __future__ import annotations

import functools
import html as html_escape
import inspect
import logging
import os
import re
import unicodedata
from itertools import islice
from pathlib import Path

from exchangelib import FileAttachment, HTMLBody
from exchangelib.errors import EWSError

from config import load_config
from ews_client import (
    EwsToolError,
    expand_distribution_list,
    friendly_ews_error,
    get_account,
    get_message_by_id,
    resolve_directory_names,
    resolve_folder,
    walk_mail_folders,
)
from html_to_md import body_to_markdown, make_snippet

try:
    from mcp.server.fastmcp.exceptions import ToolError
except ImportError:  # pragma: no cover - fallback for older SDK layouts
    class ToolError(Exception):
        pass

logger = logging.getLogger("ews_mcp")

BODY_CHAR_LIMIT = 20000
SNIPPET_LENGTH = 200

PREVIEW_NOTE = (
    "PREVIEW ONLY - nothing was executed. Show this preview to the user and "
    "wait for their explicit approval. Only then call the same tool again "
    "with the same arguments plus confirm=true."
)

DRAFT_MODE_NOTE = (
    "DRAFT MODE (EWS_MODE=draft): this server cannot send mail at all. "
    "confirm=true saves the message as a draft in the Drafts folder; the "
    "user reviews and sends it from their own mail client. Say so explicitly "
    "instead of telling the user the message was sent."
)

_LIST_FIELDS = ("id", "datetime_received", "sender", "subject", "is_read",
                "has_attachments", "text_body")

# Address book. ResolveNames never returns more than 100 candidates.
RESOLVE_NAMES_CAP = 100
GROUP_TYPE = "PublicDL"         # directory distribution group, expandable by address
MAX_GROUP_DEPTH = 10            # nesting guard for recursive expansion
GROUP_MEMBERS_DEFAULT = 200
GROUP_MEMBERS_CAP = 2000
GROUP_DETAILS_LIMIT = 50        # details cost one directory lookup per member
_CONTACT_DETAILS = (("title", "job_title"), ("department", "department"),
                    ("company", "company_name"), ("office", "office"))


def _sending_disabled() -> bool:
    """True when the configured mode forbids putting mail on the wire."""
    return load_config().mode != "full"


def _require_writable() -> None:
    """Guard for mutating tools. In read mode they are not even registered;
    this is the second line of defence in case one is called anyway."""
    if load_config().mode == "read":
        raise ToolError("This server runs in read-only mode (EWS_MODE=read).")


def _save_as_draft(draft, action: str, message_id: str) -> dict:
    """Save a prepared reply/forward to Drafts instead of sending it."""
    account = get_account()
    saved = draft.save(account.drafts)
    draft_id = getattr(saved, "id", None)
    logger.info("%s saved as draft for id=%s", action, message_id[-16:])
    return {
        "status": "draft_saved",
        "action": action,
        "draft_id": draft_id,
        "folder": account.drafts.name,
        "detail": (
            "Nothing was sent. The message is waiting in Drafts - the user "
            "must review and send it from their mail client."
        ),
    }


def _tool_guard(fn):
    """Convert internal exceptions into short, readable tool errors."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ToolError:
            raise
        except Exception as exc:
            logger.info("%s failed: %s", fn.__name__, type(exc).__name__)
            raise ToolError(friendly_ews_error(exc)) from exc

    return wrapper


# --- formatting helpers --------------------------------------------------

def _mailbox_str(mailbox) -> str:
    if mailbox is None:
        return ""
    name = (mailbox.name or "").strip()
    email = mailbox.email_address or ""
    if name and name.lower() != email.lower():
        return f"{name} <{email}>"
    return email


def _format_dt(dt) -> str:
    if dt is None:
        return ""
    try:
        dt = dt.astimezone()  # convert to local time
    except Exception:
        pass
    return dt.isoformat(timespec="minutes")


_URL_RE = re.compile(r"https?://[^\s<>\"']+")


def _text_to_html(text: str) -> str:
    """Escape plain text and preserve line breaks for an HTML mail body.

    Bare http(s) URLs are wrapped in <a> so they arrive clickable. The body
    goes out as HTML, and there a plain URL is only a text node - clients
    autolink bare URLs in text/plain bodies, never in HTML ones.
    """
    parts: list[str] = []
    pos = 0
    for match in _URL_RE.finditer(text):
        parts.append(html_escape.escape(text[pos:match.start()]))
        # Trailing punctuation belongs to the sentence, not to the URL.
        url = match.group().rstrip(".,;:!?)")
        escaped = html_escape.escape(url)
        parts.append(f'<a href="{escaped}">{escaped}</a>')
        parts.append(html_escape.escape(text[match.start() + len(url):match.end()]))
        pos = match.end()
    parts.append(html_escape.escape(text[pos:]))
    return "".join(parts).replace("\n", "<br>\n")


def _prefixed_subject(subject: str | None, prefixes: tuple[str, ...], prefix: str) -> str:
    subject = subject or ""
    pattern = r"^\s*(" + "|".join(prefixes) + r")\s*:"
    if re.match(pattern, subject, re.IGNORECASE):
        return subject
    return f"{prefix}{subject}"


def _parse_recipients(to) -> list[str]:
    if isinstance(to, str):
        parts = [p.strip() for p in re.split(r"[,;]", to)]
    else:
        parts = [str(p).strip() for p in to]
    recipients = [p for p in parts if p]
    if not recipients:
        raise EwsToolError("No recipients given.")
    for r in recipients:
        if "@" not in r:
            raise EwsToolError(f"Invalid recipient address: {r!r}")
    return recipients


def _reply_recipients(item, reply_all: bool) -> tuple[list[str], list[str]]:
    """Best-effort preview of reply recipients (the server computes the
    authoritative list when the reply is sent)."""
    me = load_config().email.lower()
    seen: set[str] = set()

    def _add(bucket: list[str], mailbox) -> None:
        email = (getattr(mailbox, "email_address", None) or "").lower()
        if not email or email == me or email in seen:
            return
        seen.add(email)
        bucket.append(_mailbox_str(mailbox))

    to: list[str] = []
    cc: list[str] = []
    for mailbox in (item.reply_to or [item.sender or item.author]):
        _add(to, mailbox)
    if reply_all:
        for mailbox in item.to_recipients or []:
            _add(to, mailbox)
        for mailbox in item.cc_recipients or []:
            _add(cc, mailbox)
    if not to:  # replying to yourself
        to = [_mailbox_str(item.sender or item.author)]
    return to, cc


def _message_brief(item) -> dict:
    return {
        "id": item.id,
        "subject": item.subject or "",
        "from": _mailbox_str(item.sender or item.author),
        "date": _format_dt(item.datetime_received),
    }


def _directory_entry(mailbox, contact=None) -> dict:
    """Address-book row: name, email, type, plus contact details when known."""
    name = (mailbox.name or "").strip() or (getattr(contact, "display_name", None) or "")
    entry = {
        "name": name,
        "email": mailbox.email_address or "",
        "type": mailbox.mailbox_type or "Unknown",
    }
    if contact is not None:
        for key, attr in _CONTACT_DETAILS:
            value = getattr(contact, attr, None)
            if value:
                entry[key] = value
    return entry


def _collect_group_members(address: str, name: str, recursive: bool):
    """Walk a group and, if recursive, its nested groups - each one once.

    Returns (members, nested_groups, cut_short): people deduplicated by
    address, the nested groups that were expanded, and the names of groups
    whose member list the server truncated. Direct members are taken before
    descending, so a person who is both a direct and a nested member counts
    as direct.
    """
    members: list[dict] = []
    nested: list[dict] = []
    cut_short: list[str] = []
    seen_people: set[str] = set()
    seen_groups = {address.lower()}

    def walk(addr: str, label: str, depth: int) -> None:
        mailboxes, complete = expand_distribution_list(addr)
        if not complete:
            cut_short.append(label)
        subgroups = []
        for mailbox in mailboxes:
            entry = _directory_entry(mailbox)
            email = entry["email"].lower()
            if (recursive and entry["type"] == GROUP_TYPE and email
                    and depth < MAX_GROUP_DEPTH):
                if email not in seen_groups:
                    seen_groups.add(email)
                    subgroups.append(entry)
                continue
            key = email or f"name:{entry['name'].lower()}"
            if key in seen_people:
                continue
            seen_people.add(key)
            if depth > 1:
                entry["via"] = label
            members.append(entry)
        for sub in subgroups:
            sub_label = sub["name"] or sub["email"]
            nested.append({"name": sub["name"], "email": sub["email"], "parent": label})
            walk(sub["email"], sub_label, depth + 1)

    walk(address, name, 1)
    return members, nested, cut_short


def _add_contact_details(members: list[dict]) -> None:
    """Fill title/department/company/office for people and mail contacts,
    one lookup each."""
    for entry in members:
        if entry["type"] == GROUP_TYPE or not entry["email"]:
            continue
        found = resolve_directory_names(entry["email"])
        match = next((c for mb, c in found
                      if (mb.email_address or "").lower() == entry["email"].lower()), None)
        if match is None and len(found) == 1:  # queried a secondary address
            match = found[0][1]
        if match is None:
            continue
        for key, attr in _CONTACT_DETAILS:
            value = getattr(match, attr, None)
            if value:
                entry[key] = value


# --- tools ---------------------------------------------------------------

@_tool_guard
def list_messages(folder: str = "inbox", limit: int = 25,
                  unread_only: bool = False, query: str | None = None) -> dict:
    """List message metadata from a mail folder - never the bodies.

    Returns messages newest first: id, date, sender, subject, read flag,
    attachments flag and a ~200-character text snippet. Use get_message to
    read a specific email.

    Args:
        folder: "inbox", "sent", "drafts", "trash", "junk", a display-name
            path like "Inbox/Projects", or a folder id from list_folders.
        limit: Maximum number of messages (a server-side hard cap applies).
        unread_only: Return only unread messages.
        query: Optional Exchange search query (AQS syntax), e.g.
            'from:alice subject:report' or 'hasattachment:true'.
    """
    cfg = load_config()
    limit = max(1, min(limit, cfg.max_list_limit))
    target = resolve_folder(folder)

    def _build(fields):
        if query:
            qs = target.filter(query)
        else:
            qs = target.all()
            if unread_only:
                qs = qs.filter(is_read=False)
        return qs.order_by("-datetime_received").only(*fields)

    # AQS query strings cannot be combined with other filters, so with both
    # query and unread_only we over-fetch and drop read messages client-side.
    fetch_limit = min(limit * 3, cfg.max_list_limit * 3) if (query and unread_only) else limit
    try:
        items = list(islice(_build(_LIST_FIELDS), fetch_limit))
        snippets = True
    except EWSError:
        # Older Exchange versions do not support the TextBody property.
        items = list(islice(_build([f for f in _LIST_FIELDS if f != "text_body"]), fetch_limit))
        snippets = False

    rows = []
    for item in items:
        if unread_only and query and item.is_read:
            continue
        rows.append({
            "id": item.id,
            "date": _format_dt(item.datetime_received),
            "from": _mailbox_str(item.sender or getattr(item, "author", None)),
            "subject": item.subject or "",
            "read": bool(item.is_read),
            "attachments": bool(item.has_attachments),
            "snippet": make_snippet(getattr(item, "text_body", None), SNIPPET_LENGTH) if snippets else "",
        })
        if len(rows) >= limit:
            break

    logger.info("list_messages folder=%s returned=%d unread_only=%s query=%s",
                target.name, len(rows), unread_only, "yes" if query else "no")
    return {"folder": target.name, "count": len(rows), "messages": rows}


@_tool_guard
def get_message(message_id: str, include_quoted: bool = False) -> dict:
    """Read one email in full: headers, Markdown body, attachment list.

    HTML bodies are converted to Markdown to save tokens. Quoted thread
    history is trimmed by default - pass include_quoted=true to keep it.
    Attachments are listed with names and sizes only; their contents are
    not returned. If save_attachment is available, use it to save one to disk.

    Args:
        message_id: Message id from list_messages.
        include_quoted: Keep the quoted history of the thread in the body.
    """
    item = get_message_by_id(message_id)

    body = item.body
    is_html = isinstance(body, HTMLBody)
    markdown, trimmed = body_to_markdown(str(body) if body else "", is_html, include_quoted)
    if len(markdown) > BODY_CHAR_LIMIT:
        markdown = markdown[:BODY_CHAR_LIMIT].rstrip() + "\n\n*[Body truncated]*"
    if trimmed:
        markdown += ("\n\n*[Quoted history trimmed - call get_message with "
                     "include_quoted=true to see the full thread.]*")

    attachments = [
        {
            "name": att.name,
            "size": att.size,
            "content_type": getattr(att, "content_type", None),
            "inline": bool(getattr(att, "is_inline", False)),
        }
        for att in item.attachments or []
    ]

    logger.info("get_message id=%s include_quoted=%s", message_id[-16:], include_quoted)
    return {
        "id": item.id,
        "date": _format_dt(item.datetime_received),
        "from": _mailbox_str(item.sender or item.author),
        "to": [_mailbox_str(r) for r in item.to_recipients or []],
        "cc": [_mailbox_str(r) for r in item.cc_recipients or []],
        "subject": item.subject or "",
        "read": bool(item.is_read),
        "quoted_history_trimmed": trimmed,
        "body_markdown": markdown,
        "attachments": attachments,
    }


_UNSAFE_FILENAME = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')
_FILENAME_MAX = 150


def _safe_filename(name: str | None) -> str:
    """Reduce an attachment name to a plain file name that cannot leave the
    target folder: no directories, no control or reserved characters."""
    name = unicodedata.normalize("NFC", name or "")
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = _UNSAFE_FILENAME.sub("_", name).strip(" .")
    if not name:
        name = "attachment"
    if len(name) > _FILENAME_MAX:
        stem, dot, ext = name.rpartition(".")
        if dot and 0 < len(ext) <= 10:
            name = stem[:_FILENAME_MAX - len(ext) - 1] + "." + ext
        else:
            name = name[:_FILENAME_MAX]
    return name


def _write_new_file(directory: Path, filename: str, content: bytes) -> Path:
    """Write content to a file that did not exist before. An existing file is
    never overwritten: "name (1).ext", "name (2).ext", ... are tried instead."""
    stem, dot, ext = filename.rpartition(".")
    if not dot or not stem:
        stem, ext = filename, ""
    for n in range(1000):
        candidate = filename if n == 0 else (
            f"{stem} ({n}).{ext}" if ext else f"{stem} ({n})")
        path = directory / candidate
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
        return path
    raise ToolError(f"Too many files named like {filename!r} in the attachment folder.")


@_tool_guard
def save_attachment(message_id: str, attachment_name: str) -> dict:
    """Save one file attachment of an email to the local attachment folder.

    Returns the path of the saved file - read it with your own file tools.
    The file contents are not returned by this tool. Existing files are never
    overwritten; a numbered name is used instead. Attached emails (item
    attachments) cannot be saved.

    Args:
        message_id: Message id from list_messages.
        attachment_name: Exact attachment name as listed by get_message. If
            several attachments share the name, the first one is saved.
    """
    cfg = load_config()
    if cfg.attachment_dir is None:
        raise ToolError("Saving attachments is disabled (EWS_ATTACHMENT_DIR is not set).")

    item = get_message_by_id(message_id)
    matches = [a for a in item.attachments or [] if a.name == attachment_name]
    if not matches:
        names = [a.name for a in item.attachments or []]
        raise ToolError(f"No attachment named {attachment_name!r}. Attachments: {names}")
    att = matches[0]
    if not isinstance(att, FileAttachment):
        raise ToolError("This attachment is an attached item (e.g. an email), "
                        "not a file - it cannot be saved.")

    limit = cfg.max_attachment_mb * 1024 * 1024
    if att.size and att.size > limit:
        raise ToolError(f"Attachment is {att.size / 1048576:.1f} MB; the limit is "
                        f"{cfg.max_attachment_mb} MB (EWS_MAX_ATTACHMENT_MB).")
    content = att.content or b""  # fetched from the server only here
    if len(content) > limit:
        raise ToolError(f"Attachment exceeds the {cfg.max_attachment_mb} MB limit "
                        "(EWS_MAX_ATTACHMENT_MB).")

    cfg.attachment_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = _write_new_file(cfg.attachment_dir, _safe_filename(att.name), content)

    logger.info("save_attachment id=%s bytes=%d", message_id[-16:], len(content))
    result = {
        "status": "saved",
        "path": str(path),
        "size": len(content),
        "content_type": getattr(att, "content_type", None),
    }
    if len(matches) > 1:
        result["note"] = (f"{len(matches)} attachments share this name; "
                          "the first one was saved.")
    return result


@_tool_guard
def reply_email(message_id: str, body: str, reply_all: bool = False,
                confirm: bool = False) -> dict:
    """Reply to an email (optionally reply-all).

    SAFETY - two-step confirmation is mandatory. With confirm=false (the
    default) NOTHING is sent: the tool returns a preview with recipients,
    subject and the exact reply text. Show that preview to the user, wait
    for their explicit approval, and only then call the tool again with
    confirm=true. Never set confirm=true without the user's approval.

    The Exchange server appends the quoted original message and preserves
    threading automatically.

    Args:
        message_id: Id of the message to reply to.
        body: Reply text (plain text; line breaks are preserved).
        reply_all: Reply to all recipients instead of only the sender.
        confirm: Must be true to actually send. Default false = preview only.
    """
    _require_writable()
    if not body or not body.strip():
        raise ToolError("Reply body is empty.")
    item = get_message_by_id(message_id, require_message=True)
    action = "reply_all" if reply_all else "reply"
    subject = _prefixed_subject(item.subject, ("re", "отв"), "Re: ")
    to, cc = _reply_recipients(item, reply_all)

    if not confirm:
        return {
            "status": "preview",
            "action": action,
            "on_confirm": "save_draft" if _sending_disabled() else "send",
            "original": _message_brief(item),
            "to": to,
            "cc": cc,
            "subject": subject,
            "body": body,
            "note": DRAFT_MODE_NOTE if _sending_disabled() else PREVIEW_NOTE,
        }

    # --- past the confirmation gate: the only code path that can send ---
    html_body = HTMLBody(_text_to_html(body))
    if reply_all:
        draft = item.create_reply_all(subject, html_body)
    else:
        draft = item.create_reply(subject, html_body)

    if _sending_disabled():
        return {**_save_as_draft(draft, action, message_id), "to": to, "cc": cc,
                "subject": subject}
    draft.send()

    logger.info("%s sent for id=%s", action, message_id[-16:])
    return {"status": "sent", "action": action, "to": to, "cc": cc, "subject": subject}


@_tool_guard
def forward_email(message_id: str, to: str | list[str], body: str = "",
                  confirm: bool = False) -> dict:
    """Forward an email; original attachments are included by the server.

    SAFETY - two-step confirmation is mandatory. With confirm=false (the
    default) NOTHING is sent: the tool returns a preview with recipients,
    subject and the comment text. Show that preview to the user, wait for
    their explicit approval, and only then call the tool again with
    confirm=true. Never set confirm=true without the user's approval.

    Args:
        message_id: Id of the message to forward.
        to: Recipient address(es) - a list or a comma/semicolon-separated string.
        body: Optional comment placed above the forwarded message.
        confirm: Must be true to actually send. Default false = preview only.
    """
    _require_writable()
    recipients = _parse_recipients(to)
    item = get_message_by_id(message_id, require_message=True)
    subject = _prefixed_subject(item.subject, ("fw", "fwd", "пересл"), "Fw: ")

    if not confirm:
        return {
            "status": "preview",
            "action": "forward",
            "on_confirm": "save_draft" if _sending_disabled() else "send",
            "original": _message_brief(item),
            "to": recipients,
            "subject": subject,
            "body": body,
            "attachments_included": bool(item.has_attachments),
            "note": DRAFT_MODE_NOTE if _sending_disabled() else PREVIEW_NOTE,
        }

    # --- past the confirmation gate: the only code path that can send ---
    html_body = HTMLBody(_text_to_html(body)) if body else HTMLBody("")
    draft = item.create_forward(subject, html_body, to_recipients=recipients)

    if _sending_disabled():
        return {**_save_as_draft(draft, "forward", message_id), "to": recipients,
                "subject": subject}
    draft.send()

    logger.info("forward sent for id=%s recipients=%d", message_id[-16:], len(recipients))
    return {"status": "sent", "action": "forward", "to": recipients, "subject": subject}


@_tool_guard
def move_message(message_id: str, target_folder: str, confirm: bool = False) -> dict:
    """Move a message to another folder.

    SAFETY - two-step confirmation is mandatory. With confirm=false (the
    default) nothing is moved: the tool returns a preview of what would move
    where. Show it to the user, wait for approval, then call again with
    confirm=true. Note: the message id changes after a move.

    Args:
        message_id: Id of the message to move.
        target_folder: Alias (inbox, trash, ...), path like "Inbox/Projects",
            or a folder id from list_folders.
        confirm: Must be true to actually move. Default false = preview only.
    """
    _require_writable()
    item = get_message_by_id(message_id)
    target = resolve_folder(target_folder)

    if not confirm:
        return {
            "status": "preview",
            "action": "move",
            "message": _message_brief(item),
            "target_folder": target.name,
            "note": PREVIEW_NOTE,
        }

    # --- past the confirmation gate ---
    item.move(target)
    logger.info("move id=%s -> folder=%s", message_id[-16:], target.name)
    return {"status": "moved", "target_folder": target.name, "new_id": item.id}


@_tool_guard
def delete_message(message_id: str, confirm: bool = False) -> dict:
    """Delete a message - SOFT delete only (moves it to Deleted Items).

    Hard/permanent deletion is not implemented in this server at all; a
    deleted message can always be recovered from Deleted Items.

    SAFETY - two-step confirmation is mandatory. With confirm=false (the
    default) nothing is deleted: the tool returns a preview of what would be
    deleted. Show it to the user, wait for approval, then call again with
    confirm=true.

    Args:
        message_id: Id of the message to delete.
        confirm: Must be true to actually delete. Default false = preview only.
    """
    _require_writable()
    item = get_message_by_id(message_id)

    if not confirm:
        return {
            "status": "preview",
            "action": "soft_delete",
            "message": _message_brief(item),
            "target_folder": "Deleted Items",
            "note": PREVIEW_NOTE,
        }

    # --- past the confirmation gate ---
    item.move_to_trash()
    logger.info("soft-delete id=%s", message_id[-16:])
    return {"status": "deleted", "detail": "Moved to Deleted Items (recoverable).",
            "new_id": item.id}


@_tool_guard
def mark_read(message_id: str, read: bool = True) -> dict:
    """Mark a message as read or unread. Safe, needs no confirmation.

    Args:
        message_id: Id of the message.
        read: True to mark as read, false to mark as unread.
    """
    _require_writable()
    item = get_message_by_id(message_id)
    item.is_read = read
    item.save(update_fields=["is_read"])
    logger.info("mark_read id=%s read=%s", message_id[-16:], read)
    return {"status": "ok", "id": item.id, "read": read}


@_tool_guard
def list_folders() -> dict:
    """List the mail folder tree with ids, unread and total counts.

    Use the returned names/ids with the folder arguments of list_messages
    and move_message. Aliases inbox, sent, drafts, trash, junk and outbox
    always work regardless of the mailbox language.
    """
    account = get_account()
    root_id = account.msg_folder_root.id
    nodes: dict[str, dict] = {}
    parents: dict[str, str] = {}
    for folder in walk_mail_folders(account):
        nodes[folder.id] = {
            "name": folder.name,
            "id": folder.id,
            "unread": folder.unread_count or 0,
            "total": folder.total_count or 0,
            "children": [],
        }
        parents[folder.id] = folder.parent_folder_id.id if folder.parent_folder_id else root_id

    roots = []
    for folder_id, node in nodes.items():
        parent = nodes.get(parents.get(folder_id))
        if parent is not None:
            parent["children"].append(node)
        else:
            roots.append(node)
    for node in nodes.values():
        node["children"].sort(key=lambda n: n["name"].lower())
    roots.sort(key=lambda n: n["name"].lower())

    logger.info("list_folders returned=%d", len(nodes))
    return {"folders": roots}


@_tool_guard
def find_recipients(query: str, limit: int = 25) -> dict:
    """Search the organization's address book (Global Address List) for
    people and distribution groups.

    Uses Exchange ambiguous name resolution: the query matches the START of
    a display name, first name, last name, alias or email address. "Sales"
    finds "Sales Managers", but "Managers" does not - a word from the middle
    of a name is not searched. The server returns at most 100 candidates.

    Each entry has name, email and type ("Mailbox" = a person, "PublicDL" =
    a distribution group) plus, where the directory has them, title,
    department, company and office. Pass a group's email to expand_group to
    list its members.

    Args:
        query: Start of a name, surname, alias or email address.
        limit: Maximum number of entries to return (at most 100).
    """
    spec = (query or "").strip()
    if not spec:
        raise ToolError("Query is empty.")
    limit = max(1, min(limit, RESOLVE_NAMES_CAP))
    entries = [_directory_entry(mb, c) for mb, c in resolve_directory_names(spec)]

    result = {"query": spec, "count": min(len(entries), limit), "entries": entries[:limit]}
    notes = []
    if len(entries) > limit:
        notes.append(f"{len(entries)} matches, only the first {limit} are listed - "
                     "raise limit or narrow the query.")
    if len(entries) >= RESOLVE_NAMES_CAP:
        notes.append("The server returns at most 100 candidates, so there may be "
                     "more matches - narrow the query.")
    if notes:
        result["notes"] = notes
    logger.info("find_recipients returned=%d", result["count"])
    return result


@_tool_guard
def expand_group(group: str, recursive: bool = True, details: bool = False,
                 limit: int = GROUP_MEMBERS_DEFAULT) -> dict:
    """List the members of a distribution group from the address book.

    `group` is the group's email address (preferred - take it from
    find_recipients) or its display name. A name must point to a single
    group: an exact name match wins, otherwise the name is matched from its
    start like in find_recipients. When several groups match, the tool
    returns status "ambiguous" with the candidates instead of guessing.

    With recursive=true (default) nested groups are expanded as well:
    `members` lists every person once, `via` names the nested group a person
    came from (absent for direct members), and `nested_groups` lists the
    groups that were expanded. With recursive=false nested groups appear in
    `members` with type "PublicDL".

    Args:
        group: Group email address or display name.
        recursive: Expand nested groups too.
        details: Add title, department, company and office for each person.
            Costs one directory lookup per member; skipped when more than
            50 members are listed.
        limit: Maximum number of members to list (default 200, at most 2000).
    """
    spec = (group or "").strip()
    if not spec:
        raise ToolError("Group is not specified.")
    candidates = [_directory_entry(mb, c) for mb, c in resolve_directory_names(spec)]

    if "@" in spec:
        target = next((e for e in candidates if e["email"].lower() == spec.lower()), None)
        if target is not None and target["type"] != GROUP_TYPE:
            raise ToolError(f"{spec} is not a distribution group (type {target['type']}).")
        if target is None:  # not in the address list - let ExpandDL decide
            target = {"name": spec, "email": spec}
    else:
        groups = [e for e in candidates if e["type"] == GROUP_TYPE and e["email"]]
        exact = [e for e in groups if e["name"].casefold() == spec.casefold()]
        if len(exact) == 1:
            groups = exact
        if not groups:
            raise ToolError(
                f"No distribution group matches {spec!r}. Names are matched from "
                "their start; look the group up with find_recipients and pass "
                "its email address."
            )
        if len(groups) > 1:
            return {
                "status": "ambiguous",
                "group": spec,
                "candidates": [{"name": g["name"], "email": g["email"]} for g in groups],
                "note": ("Several groups match. Ask the user which one is meant, "
                         "then call expand_group again with its email address."),
            }
        target = groups[0]

    limit = max(1, min(limit, GROUP_MEMBERS_CAP))
    members, nested, cut_short = _collect_group_members(
        target["email"], target["name"] or target["email"], recursive)
    total = len(members)
    members = members[:limit]

    notes = []
    if total > limit:
        notes.append(f"Only the first {limit} of {total} members are listed - raise limit to see more.")
    if cut_short:
        notes.append("The server returned an incomplete member list for: "
                     + ", ".join(cut_short) + ".")
    if details:
        if len(members) > GROUP_DETAILS_LIMIT:
            notes.append(f"details skipped: {len(members)} members listed, the limit "
                         f"for details is {GROUP_DETAILS_LIMIT}.")
        else:
            _add_contact_details(members)

    result = {
        "status": "ok",
        "group": {"name": target["name"], "email": target["email"]},
        "total": total,
        "returned": len(members),
        "members": members,
    }
    if recursive:
        result["nested_groups"] = nested
    if notes:
        result["notes"] = notes
    logger.info("expand_group members=%d nested=%d recursive=%s details=%s",
                total, len(nested), recursive, details)
    return result


READ_TOOLS = (list_messages, get_message, list_folders, find_recipients, expand_group)
# Opt-in: registered in every mode, but only when EWS_ATTACHMENT_DIR is set.
# It writes to the local disk, never to the mailbox.
ATTACHMENT_TOOLS = (save_attachment,)
WRITE_TOOLS = (mark_read, move_message, delete_message)
SEND_TOOLS = (reply_email, forward_email)
ALL_TOOLS = READ_TOOLS + WRITE_TOOLS + SEND_TOOLS


def tools_for_mode(mode: str) -> tuple:
    """Tools exposed in a given mode. In read mode the mutating tools are
    never registered, so the model cannot even attempt them."""
    if mode == "read":
        return READ_TOOLS
    return ALL_TOOLS


def register(mcp) -> None:
    """Register the tools allowed by the configured mode."""
    cfg = load_config()
    mode = cfg.mode
    tools = tools_for_mode(mode)
    if cfg.attachment_dir is not None:
        tools += ATTACHMENT_TOOLS
    for tool in tools:
        description = inspect.cleandoc(tool.__doc__ or "")
        if mode == "draft" and tool in SEND_TOOLS:
            description = f"{description}\n\n{DRAFT_MODE_NOTE}"
        mcp.tool(description=description)(tool)
    logger.info("mode=%s tools=%d", mode, len(tools))
