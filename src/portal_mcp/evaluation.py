"""MIS Teaching & Learning Evaluation: read a questionnaire and work out the "best" answers."""
import re
from html.parser import HTMLParser

# Answer scales, lowest to highest. A question is auto-answered only when all its options belong to one known
# scale, so "highest" comes from the option wording, never from the order or ids in the page.
SCALES = [s.split("|") for s in (
    "strongly disagree|disagree|neutral|agree|strongly agree",
    "poor|acceptable|satisfactory|good|very good",
    "very poor|poor|fair|good|very good|excellent",
    "very dissatisfied|dissatisfied|neutral|satisfied|very satisfied",
    "not interested at all|mild|strong|very strong",
    "0-25%|26-50%|51-75%|76-100%",
    "非常不同意|不同意|中立|同意|非常同意",
    "非常不同意|不同意|一般|同意|非常同意",
    "非常不同意|不同意|无意见|同意|非常同意",
    "非常不同意|不同意|無意見|同意|非常同意",
    "很不同意|不同意|普通|同意|很同意",
    "非常差|差|一般|好|非常好",
    "很差|差|一般|好|很好",
    "很差|差|一般|良好|优秀",
    "很差|差|一般|良好|優秀",
    "很差|差|普通|好|很好",
    "非常不满意|不满意|一般|满意|非常满意",
    "非常不滿意|不滿意|一般|滿意|非常滿意",
    "很不满意|不满意|一般|满意|很满意",
    "很不滿意|不滿意|普通|滿意|很滿意",
    "完全不感兴趣|不太感兴趣|比较感兴趣|非常感兴趣",
    "完全不感興趣|不太感興趣|比較感興趣|非常感興趣")]


def _clean_text(parts: list[str]) -> str:
    return " ".join("".join(parts).split())


class _EvaluationForm(HTMLParser):
    _titles = {"te_part_title": "question", "te_info_title_a": "course", "te_info_title_d": "semester"}
    _boundaries = {"div", "p", "li", "td", "tr", "input", "label", "textarea", "script", "style"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.questions, self.texts, self.info = {}, [], {}
        self.title = ""
        self._div_depth = 0
        self._titles_open = []
        self._label = None
        self._following = None
        self._radios = []
        self._labels_by_id = {}
        self._skip_text = False

    def handle_starttag(self, tag, attrs):
        if tag in self._boundaries:
            self._following = None
        if tag in ("div", "br", "p"):
            self.handle_data(" ")
        if tag in ("script", "style"):
            self._skip_text = True
        attrs = dict(attrs)
        if tag == "div":
            self._div_depth += 1
            classes = (attrs.get("class") or "").split()
            for cls in classes:
                if cls in self._titles:
                    self._titles_open.append((self._div_depth, self._titles[cls], []))
                    break
        elif tag == "label":
            self._label = (attrs.get("for"), [], [])
        elif tag == "input" and (attrs.get("type") or "").lower() == "radio":
            name = attrs.get("name") or ""
            q = self.questions.setdefault(name, {"text": self.title, "options": []})
            option = {"value": attrs.get("value") or "", "label": ""}
            q["options"].append(option)
            self._following = []
            self._radios.append((option, attrs.get("id"), self._following))
            if self._label is not None and not self._label[0]:
                self._label[2].append(option)
        elif tag == "textarea":
            self.texts.append({"name": attrs.get("name") or "", "label": self.title,
                               "required": (attrs.get("datatype") or "").lower().startswith("require")})

    def handle_endtag(self, tag):
        if tag in self._boundaries and tag != "input":
            self._following = None
        if tag == "div":
            if self._titles_open and self._titles_open[-1][0] == self._div_depth:
                _, kind, parts = self._titles_open.pop()
                if kind == "question":
                    self.title = _clean_text(parts)
                else:
                    self.info.setdefault(kind, _clean_text(parts))
            self._div_depth -= 1
        elif tag == "label" and self._label is not None:
            target, parts, radios = self._label
            label = _clean_text(parts)
            if target and label:
                self._labels_by_id.setdefault(target, label)
            for option in radios:
                option["label"] = label
            self._label = None
        elif tag in ("script", "style"):
            self._skip_text = False
        if tag in ("div", "p"):
            self.handle_data(" ")

    def handle_data(self, data):
        if self._skip_text:
            return
        for _, _, parts in self._titles_open:
            parts.append(data)
        if self._label is not None:
            self._label[1].append(data)
        if self._following is not None:
            self._following.append(data)

    def result(self) -> dict:
        for option, input_id, following in self._radios:
            option["label"] = self._labels_by_id.get(input_id) or option["label"] or _clean_text(following)

        def info(kind, prefix):
            value = self.info.get(kind, "")
            label, sep, text = value.partition(":")
            return text.strip() if sep and label.rstrip() == prefix else value

        return {"course": info("course", "Course/Section"),
                "semester": info("semester", "Academic Year & Semester"),
                "questions": [{"name": name, **q} for name, q in self.questions.items()],
                "texts": self.texts}


def parse_form(page: str) -> dict:
    parser = _EvaluationForm()
    parser.feed(page)
    parser.close()
    return parser.result()


def best_option(options: list[dict]) -> dict | None:
    labels = [o["label"].lower() for o in options]
    scale = next((s for s in SCALES if set(labels) <= set(s)), None)
    return options[labels.index(max(labels, key=scale.index))] if scale and labels else None


def lookup_override(text: str, answers: dict | None) -> str | None:
    """An explicit answers key that equals the question text, or is a unique substring of it."""
    if not answers:
        return None
    t = text.lower()
    exact = [str(v) for k, v in answers.items() if k.lower() == t]
    if exact:
        return exact[-1]
    hits = [str(v) for k, v in answers.items() if k.lower() in t]
    uniq = {v.lower(): v for v in hits}
    return next(iter(uniq.values())) if len(uniq) == 1 else None


def build_plan(form: dict, comment: str = "", answers: dict | None = None) -> dict:
    """What would be submitted. Anything unusual is listed in `problems` and blocks submission.

    `answers` maps a question (full text or a unique substring) to an option label, for questions
    that are not a known rating scale (e.g. medium of instruction).
    """
    problems = [] if form["questions"] else ["The questionnaire is empty or closed."]
    picked, payload = {}, {}
    for q in form["questions"]:
        wanted = lookup_override(q["text"], answers)
        if wanted is not None:
            opt = next((o for o in q["options"] if o["label"].lower() == wanted.lower()), None)
        else:
            opt = best_option(q["options"])
        picked[q["text"]] = opt["label"] if opt else None
        if opt:
            payload[q["name"]] = opt["value"]
        else:
            reason = f"No option '{wanted}' for:" if wanted is not None else "Cannot rank the options of:"
            options = ", ".join(o["label"] for o in q["options"])
            problems.append(f"{reason} {q['text']} (options: {options})")
    for t in form["texts"]:
        payload[t["name"]] = comment
        if t["required"] and not comment:
            problems.append(f"'{t['label'][:60]}' is required: pass comment=...")
    return {"answers": picked, "comment": comment, "problems": problems, "payload": {**payload, "Submit": "submit"}}
