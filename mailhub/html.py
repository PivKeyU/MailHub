"""Prepare the HTML of a mail for display.

What keeps a mail from doing harm is the frame it is shown in: no scripts, no forms, no requests (POLICY
and the sandbox attribute in app.js). The cleaning here removes what would only be in the way there, and
is a second line of defence.
"""

import re
from html import escape
from html.parser import HTMLParser

STYLE = """
html { color-scheme: light; overflow: auto hidden; }
html, body { height: auto !important; min-height: 0 !important; }
body { margin: 0; padding: 20px; background: #fff; color: #1c2128; overflow-wrap: break-word;
  font: 15px/1.6 system-ui, "PingFang SC", "Microsoft YaHei", sans-serif; }
img { max-width: 100%; object-fit: contain; }
a { color: #1f5fbf; }
blockquote { margin: 8px 0; padding-left: 12px; border-left: 3px solid #dfe3e8; color: #5b6572; }
pre { white-space: pre-wrap; }
"""

DROP = {"script", "title", "iframe", "object", "applet", "noembed", "noframes", "template", "svg", "math"}  # with their content
UNWRAP = {"head", "meta", "link", "base", "form", "input", "button", "textarea", "select", "option", "optgroup",
          "embed", "frame", "frameset", "plaintext", "xmp", "portal", "audio", "video", "source", "track"}
ATTRIBUTES = {"target", "rel", "ping", "download", "srcdoc", "srcset", "action", "formaction", "autofocus", "contenteditable", "nonce",
              "xmlns", "is", "slot"}
_REMOTE = re.compile(r"\s*(?:https?:)?//", re.I)
_REMOTE_URL = re.compile(r"url\(['\"\s]*(?:https?:)?//", re.I)
_SCREEN = re.compile(r"(?<![\w.-])(\d{1,4}(?:\.\d{1,4})?)[dsl]?v(?:h|b|min|max)\b", re.I)
_LINK = re.compile(r"(?:https?:|mailto:|tel:)", re.I)
_TINY = re.compile(r"\s*[01](?:px)?\s*", re.I)


def policy(images: bool) -> str:
    return ("sandbox allow-same-origin allow-popups allow-popups-to-escape-sandbox; default-src 'none'; style-src 'unsafe-inline'; "
            f"img-src data:{' https: http:' if images else ''}; form-action 'none'; base-uri 'none'; frame-ancestors 'self'")


def _fixed(css: str) -> str:
    """Heights relative to the screen: the frame is as high as the mail, so it would grow with itself for ever."""
    return _SCREEN.sub(lambda m: f"{float(m[1]) * 8:g}px", css)


class _Cleaner(HTMLParser):
    def __init__(self, images: bool):
        super().__init__(convert_charrefs=False)
        self.images, self.remote = images, False
        self.out: list[str] = []
        self.dropped: list[str] = []
        self.in_style = False

    def handle_starttag(self, tag, attrs):
        if tag in DROP:
            self.dropped.append(tag)
        if self.dropped or tag in UNWRAP or not re.fullmatch(r"[a-z][a-z0-9:-]*", tag):
            return
        values = {k: v or "" for k, v in reversed(attrs)}  # of a repeated attribute the first one counts
        if tag == "img" and all(_TINY.fullmatch(values.get(k, "")) for k in ("width", "height")):
            return  # only there to report that the mail was opened
        kept = []
        for name, value in values.items():
            if name.startswith("on") or name in ATTRIBUTES or not re.fullmatch(r"[a-z][a-z0-9_:.-]*", name):
                continue
            if name in ("href", "xlink:href"):
                value = re.sub(r"[\x00-\x20]+", "", value) if not value.isprintable() else value.strip()
                if not _LINK.match(value) and not value.startswith("#"):
                    continue
            elif name in ("src", "background"):
                if _REMOTE.match(value):
                    self.remote = True
                    if not self.images:
                        continue
                elif not value.strip().lower().startswith("data:image/"):
                    continue
            elif name == "style":
                self.remote = self.remote or bool(_REMOTE_URL.search(value))
                value = _fixed(value)
            kept.append((name, value))
        if tag in ("a", "area") and not values.get("href", "").startswith("#"):
            kept += [("target", "_blank"), ("rel", "noopener noreferrer")]
        self.out.append(f"<{tag}{''.join(f' {k}="{escape(v)}"' for k, v in reversed(kept))}>")
        self.in_style = tag == "style"

    def handle_endtag(self, tag):
        if self.dropped:
            if tag in self.dropped:
                del self.dropped[self.dropped.index(tag):]
        elif tag not in UNWRAP and tag not in DROP and tag not in ("html", "body") and re.fullmatch(r"[a-z][a-z0-9:-]*", tag):
            self.out.append(f"</{tag}>")
        self.in_style = False

    def handle_data(self, data):
        if not self.dropped:
            self.out.append(_fixed(data.replace("</", "")) if self.in_style else data.replace("<", "&lt;").replace(">", "&gt;"))

    def handle_entityref(self, name):
        if not self.dropped:
            self.out.append(f"&{name};")

    def handle_charref(self, name):
        if not self.dropped:
            self.out.append(f"&#{name};")


def clean(html: str, images: bool) -> tuple[str, bool]:
    """The document to show, and whether the mail has pictures on other servers."""
    cleaner = _Cleaner(images)
    cleaner.feed(html)
    cleaner.close()
    return ('<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f"<style>{STYLE}</style></head>{''.join(cleaner.out)}"), cleaner.remote
