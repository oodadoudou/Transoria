from __future__ import annotations

import codecs
import html
import re
from copy import deepcopy

import html5lib
from lxml import etree

from transoria.formats.epub_parser import (
    normalize_epub_xml_entities,
    parsed_root_preserves_body,
    repair_redundant_void_end_tags,
    trim_to_html_document_start,
)

XHTML_NAMESPACE = "http://www.w3.org/1999/xhtml"
_OPS_NAMESPACE = "http://www.idpf.org/2007/ops"
_XLINK_NAMESPACE = "http://www.w3.org/1999/xlink"
_XML_NAMESPACE = "http://www.w3.org/XML/1998/namespace"
_VOID_TAGS = frozenset(
    "area base br col embed hr img input link meta param source track wbr".split()
)
_FOREIGN_TAGS = re.compile(r"<(svg|math)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_ENCODING_LABEL = re.compile(
    r"""\A\s*(?:<\?xml\s[^>]*?encoding\s*=\s*["']|@charset\s*["'])([\w.:-]+)|<meta\b[^>]*?charset\s*=\s*["']?([\w.:-]+)""",
    re.IGNORECASE,
)
_BOMS = (
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)
# The encodings an EPUB page may use; not every reader knows the others.
_EPUB_ENCODINGS = frozenset({"utf-8", "us-ascii", "ascii", "utf-16", "utf-16le", "utf-16be"})
_META_CHARSET = re.compile(r"""(<meta\b[^>]*?\bcharset\s*=\s*["']?)[\w.:-]+""", re.IGNORECASE)
_FALLBACK_ENCODINGS = ("utf-8", "cp949", "gb18030", "cp932")
ILLEGAL_XML_CHARS = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_ILLEGAL_CHAR_REFS = re.compile(
    r"&#(?:0*(?:[0-8]|1[124-9]|2\d|3[01])|x0*(?:[0-8bcef]|1[0-9a-f]));", re.IGNORECASE
)
_XML_DECLARATION = re.compile(r"<\?xml\s[^>]*\?>", re.IGNORECASE)
_SELF_CLOSED = re.compile(r"<([A-Za-z][\w:.-]*)((?:\s+[^<>\"']*(?:\"[^\"]*\"|'[^']*'))*\s*)/>")
# Everything up to the closing tag of these is their own text, however much of the page that takes in.
_RAW_TEXT_OPEN = re.compile(r"<(title|style|script|textarea|iframe|noframes|noembed|xmp)\b[^>]*>", re.IGNORECASE)
_PAGE_START = re.compile(r"</head\b|<body\b|</body\b", re.IGNORECASE)
_BODY_START = re.compile(r"<body\b[^>]*>|</head\s*>", re.IGNORECASE)
_HIDDEN = re.compile(
    r"<!--.*?-->|<(title|style|script)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL
)
_TAG = re.compile(r"""<[A-Za-z/!?](?:"[^"]*"|'[^']*'|[^'"<>])*>""")
_KEPT_TEXT = 0.9
_TAG_PREFIX = re.compile(r"(</?)(?:html|xhtml|h|svg|ns\d+):(?=[A-Za-z])")
_CDATA = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.DOTALL)
_NAMED_ENTITY = re.compile(r"<!\[CDATA\[.*?\]\]>|&([A-Za-z][A-Za-z0-9]*);", re.DOTALL)
_XML_ENTITIES = frozenset({"amp", "lt", "gt", "quot", "apos"})
_ESCAPED_COLON = "U0003A"


def is_well_formed(raw: bytes) -> bool:
    return _strict_root(raw) is not None


def decode_document(raw: bytes) -> str:
    """Decode by BOM, then by the declared encoding, then by the ones Korean, Chinese and Japanese books use."""

    for bom, encoding in _BOMS:
        if raw.startswith(bom):
            return raw.decode(encoding, errors="replace")
    if raw[:2] == b"<\x00":
        return raw.decode("utf-16-le", errors="replace")
    if raw[:2] == b"\x00<":
        return raw.decode("utf-16-be", errors="replace")
    label = _ENCODING_LABEL.search(raw[:1024].decode("ascii", errors="ignore"))
    encodings = (label.group(1) or label.group(2),) if label else ()
    for encoding in (*encodings, *_FALLBACK_ENCODINGS):
        try:
            return raw.decode(encoding)
        except (LookupError, UnicodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def declare_utf8(text: str) -> str:
    return _META_CHARSET.sub(r"\1utf-8", text)


def repair_xhtml(raw: bytes, name: str = "page") -> bytes:
    """Return a page any reader can open, without losing its text; well-formed pages come back unchanged."""

    root = _strict_root(raw)
    if root is not None and (root.getroottree().docinfo.encoding or "utf-8").lower() in _EPUB_ENCODINGS:
        return raw
    text = ILLEGAL_XML_CHARS.sub("", _ILLEGAL_CHAR_REFS.sub("", decode_document(raw)))
    text = trim_to_html_document_start(text.encode("utf-8")).decode("utf-8")
    text = _NAMED_ENTITY.sub(_resolve_entity, _XML_DECLARATION.sub("", text)).strip()
    text = declare_utf8(text)

    # A fault in the entities or the encoding alone needs no change to the markup.
    minimal = normalize_epub_xml_entities(repair_redundant_void_end_tags(text.encode("utf-8")))
    if is_well_formed(minimal):
        return b'<?xml version="1.0" encoding="utf-8"?>\n' + minimal

    root = _browser_root(text)
    repaired = etree.tostring(root, encoding="utf-8", xml_declaration=True)
    if not is_well_formed(repaired) or not _keeps_text(text, root):
        raise ValueError(f"Invalid EPUB page: {name}")
    return repaired


def _resolve_entity(match: re.Match[str]) -> str:
    name = match.group(1)
    if name is None or name in _XML_ENTITIES:
        return match.group(0)
    value = html.entities.html5.get(f"{name};")
    if value is None:
        return match.group(0)
    if any(char in "&<>\"'\u00a0" for char in value):
        return "".join(f"&#{ord(char)};" for char in value)
    return value


def _strict_root(raw: bytes) -> etree._Element | None:
    try:
        root = etree.fromstring(
            raw, parser=etree.XMLParser(recover=False, resolve_entities=False, no_network=True)
        )
    except (etree.XMLSyntaxError, ValueError):
        return None
    # A reader without the DTD cannot resolve &nbsp; and the like.
    if any(node.tag is etree.Entity for node in root.iter()):
        return None
    return root if parsed_root_preserves_body(raw, root) else None


def _browser_root(text: str) -> etree._Element:
    text = _TAG_PREFIX.sub(r"\1", text)
    text = _CDATA.sub(lambda match: match.group(1).replace("&", "&amp;").replace("<", "&lt;"), text)
    root = html5lib.parse(
        _close_raw_text(_expand_self_closed(text)), treebuilder="lxml", namespaceHTMLElements=True
    ).getroot()
    for node in root.iter():
        if isinstance(node.tag, str):
            _restore_names(node)
    return _without_prefixes(root)


def _close_raw_text(text: str) -> str:
    """Close a ``<title>`` or ``<style>`` that was left open, before it swallows the page."""

    pieces: list[str] = []
    cursor = 0
    while opened := _RAW_TEXT_OPEN.search(text, cursor):
        name = opened.group(1)
        closing = re.compile(rf"</{name}\s*>", re.IGNORECASE).search(text, opened.end())
        reopened = re.compile(rf"<{name}\b", re.IGNORECASE).search(text, opened.end())
        if closing and (reopened is None or closing.start() < reopened.start()):
            pieces.append(text[cursor : closing.end()])
            cursor = closing.end()
            continue
        page = _PAGE_START.search(text, opened.end())
        end = page.start() if page and name.lower() in {"style", "script"} else text.find("<", opened.end())
        end = len(text) if end < 0 else end
        pieces.extend((text[cursor:end], f"</{name}>"))
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _keeps_text(source: str, root: etree._Element) -> bool:
    source = _HIDDEN.sub("", _close_raw_text(source))
    start = _BODY_START.search(source)
    expected = html.unescape(_TAG.sub("", source[start.end() if start else 0 :]))
    kept = "".join(root.xpath("//*[local-name()='body']//text()"))
    return len("".join(kept.split())) >= _KEPT_TEXT * len("".join(expected.split()))


def _without_prefixes(root: etree._Element) -> etree._Element:
    """html5lib names every tag ``html:p``, which only strict XML readers take for a paragraph."""

    def start(node: etree._Element, parent: etree._Element | None) -> etree._Element:
        namespace = etree.QName(node).namespace
        inherited = parent.nsmap.get(None) if parent is not None else None
        attributes = {name: value for name, value in node.attrib.items() if name != "xmlns"}
        nsmap = {None: namespace} if namespace and namespace != inherited else {}
        if parent is None:
            nsmap |= {"epub": _OPS_NAMESPACE, "xlink": _XLINK_NAMESPACE}
        copy = (
            etree.Element(node.tag, attributes, nsmap)
            if parent is None
            else etree.SubElement(parent, node.tag, attributes, nsmap)
        )
        copy.text = node.text
        copy.tail = node.tail if parent is not None else None
        return copy

    result = start(root, None)
    pending = [(root, result)]
    while pending:
        node, copy = pending.pop()
        for child in node:
            if isinstance(child.tag, str):
                pending.append((child, start(child, copy)))
            else:
                copy.append(deepcopy(child))
    etree.cleanup_namespaces(result)
    return result


def _expand_self_closed(text: str) -> str:
    """HTML ignores the slash of ``<title/>``, which would swallow the rest of the page."""

    def expand(match: re.Match[str]) -> str:
        name, attributes = match.groups()
        if name.lower() in _VOID_TAGS:
            return match.group(0)
        return f"<{name}{attributes.rstrip()}></{name}>"

    pieces: list[str] = []
    cursor = 0
    for foreign in _FOREIGN_TAGS.finditer(text):
        pieces.extend((_SELF_CLOSED.sub(expand, text[cursor : foreign.start()]), foreign.group(0)))
        cursor = foreign.end()
    pieces.append(_SELF_CLOSED.sub(expand, text[cursor:]))
    return "".join(pieces)


def _restore_names(node: etree._Element) -> None:
    qname = etree.QName(node)
    if _ESCAPED_COLON in qname.localname:
        local = qname.localname.rsplit(_ESCAPED_COLON, 1)[1]
        if local:
            node.tag = f"{{{qname.namespace}}}{local}" if qname.namespace else local
    for name, value in list(node.attrib.items()):
        if _ESCAPED_COLON not in name:
            continue
        del node.attrib[name]
        prefix, _, local = name.partition(_ESCAPED_COLON)
        namespace = {"epub": _OPS_NAMESPACE, "xml": _XML_NAMESPACE}.get(prefix)
        if namespace and local:
            node.set(f"{{{namespace}}}{local}", value)


__all__ = ["ILLEGAL_XML_CHARS", "XHTML_NAMESPACE", "declare_utf8", "decode_document", "is_well_formed", "repair_xhtml"]
