"""Raw RFC 5322 bytes → what the reader shows. Message HTML is untrusted: it is sanitised here and
rendered by the SPA inside a sandboxed iframe whose CSP blocks scripts and (until the user agrees)
remote images."""

import base64
import html
import re
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from typing import Any

import nh3

_TAGS = nh3.ALLOWED_TAGS | {
    "table", "thead", "tbody", "tfoot", "tr", "td", "th", "caption", "colgroup", "col", "center", "font",
    "span", "div", "img", "style", "hr", "br", "u", "s", "strike", "sub", "sup", "small", "big", "p", "pre",
    "blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "dl", "dt", "dd", "section", "header",
    "footer", "article", "main", "nav", "figure", "figcaption", "picture", "abbr", "address", "wbr",
}
_COMMON = {"style", "class", "id", "align", "valign", "width", "height", "bgcolor", "color", "dir", "title", "lang",
           "border", "background"}
_ATTRS = {tag: set(_COMMON) for tag in _TAGS} | {
    "a": _COMMON | {"href", "name"},
    "img": _COMMON | {"src", "alt"},
    "font": _COMMON | {"face", "size"},
    "td": _COMMON | {"colspan", "rowspan", "nowrap"},
    "th": _COMMON | {"colspan", "rowspan", "nowrap", "scope"},
    "table": _COMMON | {"cellpadding", "cellspacing", "frame", "rules", "summary"},
    "col": _COMMON | {"span"},
    "colgroup": _COMMON | {"span"},
    "ol": _COMMON | {"start", "type", "reversed"},
    "li": _COMMON | {"value"},
}
_INLINE_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
# Bytes of cid: images inlined as data: URIs per message. Must cover all that ComposeIn.html can hold,
# or reopening a draft loses pictures.
_INLINE_BUDGET = 6 * 1024 * 1024
_REMOTE = re.compile(r"""(?:\b(?:src|background)\s*=\s*["']?\s*|url\(\s*["']?\s*)(?:https?:)?//""", re.I)
_URL = re.compile(r"""https?://[^\s<>"']+[^\s<>"'.,;:!?)\]]""")


def sanitize_html(raw: str) -> str:
    return nh3.clean(
        raw, tags=_TAGS, attributes=_ATTRS, clean_content_tags={"script", "noscript", "template", "title"},
        url_schemes={"http", "https", "mailto", "cid"}, link_rel="noopener noreferrer nofollow",
        set_tag_attribute_values={"a": {"target": "_blank"}}, strip_comments=True)


def text_to_html(text: str) -> str:
    escaped = html.escape(text)
    linked = _URL.sub(lambda m: f'<a href="{m.group(0)}">{m.group(0)}</a>', escaped)
    return f'<div style="white-space:pre-wrap;word-break:break-word">{linked}</div>'


def has_remote_content(sanitized: str) -> bool:
    return bool(_REMOTE.search(sanitized))


def _content(part: EmailMessage) -> str:
    try:
        return part.get_content()
    except (LookupError, UnicodeError, AssertionError):  # unknown/lying charset
        return (part.get_payload(decode=True) or b"").decode("utf-8", "replace")


def addresses(msg: EmailMessage, name: str) -> list[dict[str, str]]:
    try:
        header = msg[name]
        if header is None:
            return []
        return [{"name": a.display_name, "email": a.addr_spec} for a in header.addresses]
    except Exception:  # noqa: BLE001 - malformed header: show it raw rather than fail the whole message
        return [{"name": str(msg.get(name, "")), "email": ""}]


def header(msg: EmailMessage, name: str) -> str:
    try:
        return str(msg.get(name) or "")
    except Exception:  # noqa: BLE001
        return ""


def parse_headers(raw: bytes) -> EmailMessage:
    return BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)  # type: ignore[return-value]


def _filename(part: EmailMessage) -> str:
    name = part.get_filename() or ""
    name = re.sub(r"[\x00-\x1f\x7f/\\]+", "_", name).strip(" .")
    return name[:200] or "attachment"


@dataclass
class ParsedMessage:
    subject: str
    sender: list[dict[str, str]]
    to: list[dict[str, str]]
    cc: list[dict[str, str]]
    bcc: list[dict[str, str]]
    reply_to: list[dict[str, str]]
    message_id: str
    references: str
    html: str
    has_remote_content: bool
    attachments: list[dict[str, Any]] = field(default_factory=list)


def _split(msg: EmailMessage) -> tuple[EmailMessage | None, EmailMessage | None, list[EmailMessage], dict]:
    html_part = msg.get_body(preferencelist=("html",))
    text_part = msg.get_body(preferencelist=("plain",))
    body_ids = {id(html_part), id(text_part)}
    attachments, inline = [], {}
    # shortcut: parts of attached messages (message/rfc822) are listed as attachments of this one;
    # render forwarded messages inline if users ask for it.
    for part in msg.walk():
        if part.is_multipart() or id(part) in body_ids:
            continue
        disposition = part.get_content_disposition()
        cid = (part.get("Content-ID") or "").strip().strip("<>")
        if cid and part.get_content_type() in _INLINE_IMAGE_TYPES and disposition != "attachment":
            inline[cid] = part
        elif disposition == "attachment" or part.get_filename() or part.get_content_maintype() != "text":
            attachments.append(part)
    return html_part, text_part, attachments, inline


def parse_message(raw: bytes) -> ParsedMessage:
    msg: EmailMessage = BytesParser(policy=policy.default).parsebytes(raw)  # type: ignore[assignment]
    html_part, text_part, attachments, inline = _split(msg)
    if html_part is not None:
        body = sanitize_html(_content(html_part))
    else:
        body = text_to_html(_content(text_part)) if text_part is not None else ""

    budget = _INLINE_BUDGET

    def _inline(m: re.Match[str]) -> str:
        nonlocal budget
        part = inline.get(html.unescape(m.group(1)))
        data = part.get_payload(decode=True) if part is not None else None
        if not data or len(data) > budget:
            return m.group(0)
        budget -= len(data)
        return f"data:{part.get_content_type()};base64,{base64.b64encode(data).decode()}"

    body = re.sub(r"cid:([^\"'\s)>]+)", _inline, body)
    return ParsedMessage(
        subject=header(msg, "Subject"), sender=addresses(msg, "From"), to=addresses(msg, "To"),
        cc=addresses(msg, "Cc"), bcc=addresses(msg, "Bcc"), reply_to=addresses(msg, "Reply-To"),
        message_id=header(msg, "Message-ID"),
        references=header(msg, "References"), html=body, has_remote_content=has_remote_content(body),
        attachments=[{"index": i, "filename": _filename(p), "content_type": p.get_content_type(),
                      "size": len(p.get_payload(decode=True) or b"")} for i, p in enumerate(attachments)])


def attachments(raw: bytes, indexes: list[int]) -> list[tuple[str, bytes] | None]:
    """Several attachments from one parse of the message (None for an index that doesn't exist)."""
    msg: EmailMessage = BytesParser(policy=policy.default).parsebytes(raw)  # type: ignore[assignment]
    parts = _split(msg)[2]
    return [(_filename(parts[i]), parts[i].get_payload(decode=True) or b"") if 0 <= i < len(parts) else None
            for i in indexes]
