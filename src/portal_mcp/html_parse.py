"""Small HTML extractors for server-rendered portal pages."""

from dataclasses import dataclass
from html.parser import HTMLParser


_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_P_CLOSERS = frozenset(
    "address article aside blockquote details dialog div dl dt dd fieldset figcaption figure footer form "
    "h1 h2 h3 h4 h5 h6 header hgroup hr li main menu nav ol p pre search section table ul".split())
_P_BOUNDARY = frozenset("applet button caption html marquee object table td template th".split())
_TABLE_BOUNDARY = frozenset("table thead tbody tfoot".split())


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self._hidden = None

    def handle_data(self, data):
        if self._hidden is None:
            self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._hidden = tag
        elif tag == "br" and self._hidden is None:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == self._hidden:
            self._hidden = None


@dataclass
class Element:
    tag: str
    attrs: dict[str, str]
    inner_html: str = ""

    @property
    def text(self) -> str:
        parser = _Text()
        parser.feed(self.inner_html)
        parser.close()
        return "".join(parser.parts).strip()


class _Elements(HTMLParser):
    def __init__(self, source, tags, predicate):
        super().__init__()
        self.source = source
        self.tags = tags
        self.predicate = predicate
        self.lines = [0]
        self.lines.extend(i + 1 for i, c in enumerate(source) if c == "\n")
        self.stack = []
        self.elements = []

    def _offset(self):
        line, column = self.getpos()
        return self.lines[line - 1] + column

    def _close(self, index, end):
        for _, element, start in self.stack[index:]:
            if element is not None:
                element.inner_html = self.source[start:end]
        del self.stack[index:]

    def _imply_end(self, targets, boundary, start):
        for i in range(len(self.stack) - 1, -1, -1):
            open_tag = self.stack[i][0]
            if open_tag in boundary:
                break
            if open_tag in targets:
                self._close(i, start)
                break

    def _start(self, tag, attrs, closed):
        if self.stack and self.stack[-1][0] in ("textarea", "title"):
            return
        start = self._offset()
        if tag in _P_CLOSERS:
            self._imply_end({"p"}, _P_BOUNDARY, start)
        if tag in ("td", "th"):
            self._imply_end({"td", "th"}, _TABLE_BOUNDARY | {"tr"}, start)
        elif tag == "tr":
            self._imply_end({"tr"}, _TABLE_BOUNDARY, start)
        if tag in ("li", "option", "optgroup"):
            boundary = {"ul", "ol", "menu"} if tag == "li" else {"select", "datalist"}
            for i in range(len(self.stack) - 1, -1, -1):
                open_tag = self.stack[i][0]
                if open_tag in boundary:
                    break
                if open_tag == tag or tag == "optgroup" and open_tag == "option":
                    self._close(i, start)
                    if open_tag == tag:
                        break

        element = None
        if self.tags is None or tag in self.tags:
            values = {}
            for name, value in attrs:
                values.setdefault(name, value if value is not None else "")
            if self.predicate is None or self.predicate(values):
                element = Element(tag, values)
                self.elements.append(element)
        if not closed and tag not in _VOID:
            self.stack.append((tag, element, start + len(self.get_starttag_text())))

    def handle_starttag(self, tag, attrs):
        self._start(tag, attrs, False)

    def handle_startendtag(self, tag, attrs):
        self._start(tag, attrs, True)

    def handle_endtag(self, tag):
        if self.stack and self.stack[-1][0] in ("textarea", "title") and self.stack[-1][0] != tag:
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                self._close(i, self._offset())
                break


def extract_elements(source, tags=None, predicate=None) -> list[Element]:
    """Return matching elements in source order, with their complete inner HTML."""
    if isinstance(tags, str):
        tags = {tags}
    parser = _Elements(source, tags, predicate)
    parser.feed(source)
    parser.close()
    parser._close(0, len(source))
    return parser.elements


def parse_inputs(source) -> list[dict[str, str]]:
    return [element.attrs for element in extract_elements(source, "input")]


def parse_forms(source) -> list[dict]:
    """Return attributes, action, and all form controls in document order."""
    return [{"attrs": form.attrs, "action": form.attrs.get("action", ""),
             "controls": extract_elements(form.inner_html, {"input", "select", "textarea", "button"})}
            for form in extract_elements(source, "form")]


def parse_links(source) -> list[dict]:
    return [{**link.attrs, "text": " ".join(link.text.split())} for link in extract_elements(source, "a")]


def parse_options(source, select=None) -> list[dict]:
    """Read options from selects matching an optional attribute predicate."""
    return [{"id": option.attrs.get("value", name), "name": name, "selected": "selected" in option.attrs}
            for element in extract_elements(source, "select", select)
            for option in extract_elements(element.inner_html, "option")
            for name in [" ".join(option.text.split())]]
