"""Save an email draft. Never sends.

Gmail: IMAP APPEND into [Gmail]/Drafts with the \\Draft flag.
No app password: write drafts/<file>.eml and a .txt copy.
"""
import imaplib
import re
from email.message import EmailMessage
from email.utils import formatdate

import config

DRAFTS = config.ROOT / "drafts"


def gmail_creds():
    """Address and app password from .env, or an unlocked vault entry. Never for the model prompt."""
    addr = (config.env("GMAIL_ADDRESS") or "").strip()
    password = (config.env("GMAIL_APP_PASSWORD") or "").strip()
    if addr and password:
        return addr, password
    try:
        import vault
        if not vault.status().get("unlocked"):
            return addr, password
        for entry in vault.list_entries("gmail").get("entries") or []:
            site = (entry.get("site") or "").lower()
            user = (entry.get("username") or "").strip()
            secret = (entry.get("password") or "").strip()
            if secret and ("gmail" in site or user.endswith("@gmail.com")):
                return addr or user, secret
    except Exception:
        pass
    return addr, password


def message_bytes(addr, to, subject, body):
    msg = EmailMessage()
    msg["From"] = addr or "Terrance Coulter"
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg.set_content(body)
    return msg.as_bytes()


def save_local(to, subject, body):
    DRAFTS.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", (subject or "draft").lower()).strip("-")[:40] or "draft"
    stamp = formatdate(localtime=True).replace(",", "").replace(" ", "-").replace(":", "")
    eml = DRAFTS / f"{stamp}-{slug}.eml"
    text = DRAFTS / f"{stamp}-{slug}.txt"
    eml.write_bytes(message_bytes(config.env("GMAIL_ADDRESS"), to, subject, body))
    text.write_text(f"To: {to}\nSubject: {subject}\n\n{body}\n")
    return {"where": "file", "path": str(eml), "text_path": str(text)}


def save_gmail(addr, password, to, subject, body):
    """APPEND only. There is no send method on this path."""
    raw = message_bytes(addr, to, subject, body)
    imap = imaplib.IMAP4_SSL("imap.gmail.com")
    try:
        imap.login(addr, password)
        typ, _ = imap.append("[Gmail]/Drafts", "\\Draft", None, raw)
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    if typ != "OK":
        raise RuntimeError("Could not save the Gmail draft")
    return {"where": "gmail", "folder": "[Gmail]/Drafts"}


def save_draft(to, subject, body):
    addr, password = gmail_creds()
    if addr and password:
        saved = save_gmail(addr, password, to, subject, body)
    else:
        saved = save_local(to, subject, body)
    return saved


def split_draft(text, fallback_subject):
    lines = (text or "").strip().splitlines()
    subject = (fallback_subject or "Note").strip() or "Note"
    start = 0
    if lines and lines[0].lower().startswith("subject:"):
        subject = lines[0].split(":", 1)[1].strip() or subject
        start = 2 if len(lines) > 1 and not lines[1].strip() else 1
    body = "\n".join(lines[start:]).strip() or (text or "").strip()
    if "terrance" not in body.lower():
        body += "\n\nTerrance Coulter"
    return subject, body


def draft_prompt(job):
    return (
        "Draft one email in Terrance Coulter's voice. Start with a line 'Subject: ...', "
        "then a blank line, then the body. Do not say you are an AI. Do not include any password or secret.\n\n"
        f"To: {job.get('to') or ''}\n"
        f"Subject or topic: {job.get('subject') or job.get('topic') or ''}\n"
        f"Key points:\n{job.get('points') or job.get('key_points') or ''}\n\n"
        f"Earlier thread, if any:\n{job.get('thread') or '(none)'}\n"
    )


def compose_args(to, subject, body):
    """Open Gmail's compose screen. This list has no tap and no send key."""
    return ["am", "start", "-a", "android.intent.action.SENDTO", "-d", f"mailto:{to}",
            "--es", "android.intent.extra.SUBJECT", (subject or "")[:200],
            "--es", "android.intent.extra.TEXT", (body or "")[:1000]]


def open_gmail_compose(to, subject, body):
    if not (config.env("ADB_PORT") or "").strip():
        return "Phone ADB is not connected, so the compose screen stayed closed."
    try:
        import phone_access
        dev = phone_access.ensure()
        phone_access._shell(dev, *compose_args(to, subject, body))
    except Exception as e:
        return f"Could not open the compose screen ({e}). The draft is still saved."
    return "Opened the Gmail compose screen. Nothing was sent."
