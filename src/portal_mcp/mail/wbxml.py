"""Minimal WBXML codec for Exchange ActiveSync (MS-ASWBXML code pages).

Tag names are not unique across code pages, so nodes are addressed as "Page:Name"
and lookups use (page, name). The wire format is WBXML 1.3, UTF-8, empty string table.
"""
from __future__ import annotations

PAGES: dict[int, tuple[str, dict[int, str]]] = {
    0: ("AirSync", {0x05: "Sync", 0x06: "Responses", 0x07: "Add", 0x08: "Change", 0x09: "Delete", 0x0A: "Fetch",
                    0x0B: "SyncKey", 0x0C: "ClientId", 0x0D: "ServerId", 0x0E: "Status", 0x0F: "Collection",
                    0x10: "Class", 0x12: "CollectionId", 0x13: "GetChanges", 0x14: "MoreAvailable",
                    0x15: "WindowSize", 0x16: "Commands", 0x17: "Options", 0x18: "FilterType", 0x1B: "Conflict",
                    0x1C: "Collections", 0x1D: "ApplicationData", 0x1E: "DeletesAsMoves", 0x20: "Supported",
                    0x21: "SoftDelete", 0x22: "MIMESupport", 0x23: "MIMETruncation", 0x24: "Wait", 0x25: "Limit",
                    0x26: "Partial", 0x27: "ConversationMode", 0x28: "MaxItems", 0x29: "HeartbeatInterval"}),
    1: ("Contacts", {}),
    2: ("Email", {0x05: "Attachment", 0x06: "Attachments", 0x07: "AttName", 0x08: "AttSize", 0x09: "Att0Id",
                   0x0A: "AttMethod", 0x0B: "AttRemoved", 0x0C: "Body", 0x0D: "BodySize", 0x0E: "BodyTruncated",
                   0x0F: "DateReceived", 0x10: "DisplayName", 0x11: "DisplayTo", 0x12: "Importance",
                   0x13: "MessageClass", 0x14: "Subject", 0x15: "Read", 0x16: "To", 0x17: "Cc", 0x18: "From",
                   0x19: "ReplyTo", 0x1A: "AllDayEvent", 0x1B: "Categories", 0x1C: "Category", 0x1D: "DtStamp",
                   0x1E: "EndTime", 0x1F: "InstanceType", 0x20: "BusyStatus", 0x21: "Location",
                   0x22: "MeetingRequest", 0x23: "Organizer", 0x24: "RecurrenceId", 0x25: "Reminder",
                   0x26: "ResponseRequested", 0x27: "Recurrences", 0x28: "Recurrence", 0x29: "Type",
                   0x2A: "Until", 0x2B: "Occurrences", 0x2C: "Interval", 0x2D: "DayOfWeek", 0x2E: "DayOfMonth",
                   0x2F: "WeekOfMonth", 0x30: "MonthOfYear", 0x31: "StartTime", 0x32: "Sensitivity",
                   0x33: "TimeZone", 0x34: "GlobalObjId", 0x35: "ThreadTopic", 0x36: "MIMEData",
                   0x37: "MIMETruncated", 0x38: "MIMESize", 0x39: "InternetCPID", 0x3A: "Flag",
                   0x3B: "FlagStatus", 0x3C: "ContentClass", 0x3D: "FlagType", 0x3E: "CompleteTime",
                   0x3F: "DisallowNewTimeProposal"}),
    3: ("AirNotify", {}),
    4: ("Calendar", {}),
    5: ("Move", {0x05: "MoveItems", 0x06: "Move", 0x07: "SrcMsgId", 0x08: "SrcFldId", 0x09: "DstFldId",
                 0x0A: "Response", 0x0B: "Status", 0x0C: "DstMsgId"}),
    6: ("GetItemEstimate", {0x05: "GetItemEstimate", 0x06: "Version", 0x07: "Collections", 0x08: "Collection",
                            0x09: "Class", 0x0A: "CollectionId", 0x0B: "DateTime", 0x0C: "Estimate",
                            0x0D: "Response", 0x0E: "Status"}),
    7: ("FolderHierarchy", {0x07: "DisplayName", 0x08: "ServerId", 0x09: "ParentId", 0x0A: "Type", 0x0C: "Status",
                            0x0E: "Changes", 0x0F: "Add", 0x10: "Delete", 0x11: "Update", 0x12: "SyncKey",
                            0x13: "FolderCreate", 0x14: "FolderDelete", 0x15: "FolderUpdate",
                            0x16: "FolderSync", 0x17: "Count"}),
    8: ("MeetingResponse", {}),
    9: ("Tasks", {}),
    10: ("ResolveRecipients", {}),
    11: ("ValidateCert", {}),
    12: ("Contacts2", {}),
    13: ("Ping", {0x05: "Ping", 0x06: "AutdState", 0x07: "Status", 0x08: "HeartbeatInterval", 0x09: "Folders",
                  0x0A: "Folder", 0x0B: "Id", 0x0C: "Class", 0x0D: "MaxFolders"}),
    14: ("Provision", {0x05: "Provision", 0x06: "Policies", 0x07: "Policy", 0x08: "PolicyType", 0x09: "PolicyKey",
                       0x0A: "Data", 0x0B: "Status", 0x0C: "RemoteWipe", 0x0D: "EASProvisionDoc"}),
    15: ("Search", {0x05: "Search", 0x07: "Store", 0x08: "Name", 0x09: "Query", 0x0A: "Options", 0x0B: "Range",
                    0x0C: "Status", 0x0D: "Response", 0x0E: "Result", 0x0F: "Properties", 0x10: "Total",
                    0x11: "EqualTo", 0x12: "Value", 0x13: "And", 0x14: "Or", 0x15: "FreeText",
                    0x17: "DeepTraversal", 0x18: "LongId", 0x19: "RebuildResults", 0x1A: "LessThan",
                    0x1B: "GreaterThan", 0x1C: "Schema", 0x1D: "Supported"}),
    16: ("GAL", {}),
    17: ("AirSyncBase", {0x05: "BodyPreference", 0x06: "Type", 0x07: "TruncationSize", 0x08: "AllOrNone",
                         0x0A: "Body", 0x0B: "Data", 0x0C: "EstimatedDataSize", 0x0D: "Truncated",
                         0x0E: "Attachments", 0x0F: "Attachment", 0x10: "DisplayName", 0x11: "FileReference",
                         0x12: "Method", 0x13: "ContentId", 0x14: "ContentLocation", 0x15: "IsInline",
                         0x16: "NativeBodyType", 0x17: "ContentType", 0x18: "Preview",
                         0x19: "BodyPartPreference", 0x1A: "BodyPart", 0x1B: "Status"}),
    18: ("Settings", {}),
    19: ("DocumentLibrary", {}),
    20: ("ItemOperations", {0x05: "ItemOperations", 0x06: "Fetch", 0x07: "Store", 0x08: "Options", 0x09: "Range",
                            0x0A: "Total", 0x0B: "Properties", 0x0C: "Data", 0x0D: "Status", 0x0E: "Response",
                            0x0F: "Version", 0x10: "Schema", 0x11: "Part", 0x12: "EmptyFolderContents",
                            0x13: "DeleteSubFolders", 0x14: "UserName", 0x15: "Password", 0x16: "Move",
                            0x17: "DstFldId", 0x18: "ConversationId", 0x19: "MoveAlways"}),
    21: ("ComposeMail", {0x05: "SendMail", 0x06: "SmartForward", 0x07: "SmartReply", 0x08: "SaveInSentItems",
                         0x09: "ReplaceMime", 0x0B: "Source", 0x0C: "FolderId", 0x0D: "ItemId", 0x0E: "LongId",
                         0x0F: "InstanceId", 0x10: "Mime", 0x11: "ClientId", 0x12: "Status", 0x13: "AccountId"}),
    22: ("Email2", {0x05: "UmCallerID", 0x06: "UmUserNotes", 0x07: "UmAttDuration", 0x08: "UmAttOrder",
                    0x09: "ConversationId", 0x0A: "ConversationIndex", 0x0B: "LastVerbExecuted",
                    0x0C: "LastVerbExecutionTime", 0x0D: "ReceivedAsBcc", 0x0E: "Sender",
                    0x0F: "CalendarType", 0x10: "IsLeapMonth", 0x11: "AccountId", 0x12: "FirstDayOfWeek",
                    0x13: "MeetingMessageType"}),
}
NAME2TOK = {(p, n): t for p, (_, tags) in PAGES.items() for t, n in tags.items()}
# tag names are not unique across pages; lookups use (page, name). Node.tag is "Page:Name".


class Node:
    __slots__ = ("tag", "children", "value")

    def __init__(self, tag: str, value=None, children=None):
        self.tag, self.value, self.children = tag, value, list(children or [])

    @property
    def name(self) -> str:
        return self.tag.split(":", 1)[1]

    def find(self, name: str):
        for c in self.children:
            if c.name == name or c.tag == name:
                return c
        return None

    def findall(self, name: str):
        return [c for c in self.children if c.name == name or c.tag == name]

    def text(self, name: str, default=None):
        c = self.find(name)
        if c is None:
            return default
        v = c.value
        if isinstance(v, bytes):
            return v.decode("utf-8", "replace")
        return v if v is not None else default

    def dump(self, depth=0) -> str:
        pad = "  " * depth
        v = self.value
        if isinstance(v, bytes):
            v = f"<{len(v)} bytes>"
        s = f"{pad}{self.tag}" + (f" = {str(v)[:120]!r}" if v is not None else "") + "\n"
        return s + "".join(c.dump(depth + 1) for c in self.children)


def E(tag: str, *children, value=None) -> Node:
    """Build node: tag is 'Page:Name'; children may be Nodes; value str/bytes."""
    return Node(tag, value, [c for c in children if c is not None])


def encode(root: Node) -> bytes:
    out = bytearray(b"\x03\x01\x6a\x00")  # WBXML 1.3, unknown public id, UTF-8, empty string table
    page = [0]

    def mb(n: int) -> bytes:
        b = [n & 0x7F]
        n >>= 7
        while n:
            b.append((n & 0x7F) | 0x80)
            n >>= 7
        return bytes(reversed(b))

    def walk(n: Node):
        pname, name = n.tag.split(":", 1)
        pid = next(p for p, (pn, _) in PAGES.items() if pn == pname)
        if pid != page[0]:
            out.extend((0x00, pid))
            page[0] = pid
        tok = NAME2TOK[(pid, name)]
        has = n.value is not None or n.children
        out.append(tok | (0x40 if has else 0))
        if n.value is not None:
            if isinstance(n.value, bytes):
                out.append(0xC3)
                out.extend(mb(len(n.value)))
                out.extend(n.value)
            else:
                out.append(0x03)
                out.extend(str(n.value).encode("utf-8"))
                out.append(0)
        for c in n.children:
            walk(c)
        if has:
            out.append(0x01)

    walk(root)
    return bytes(out)


def decode(data: bytes) -> Node | None:
    if not data:
        return None
    i = 1  # The version byte precedes all multi-byte header fields.

    def mb() -> int:
        nonlocal i
        n = 0
        for _ in range(5):
            if i == len(data):
                raise ValueError("Truncated WBXML multi-byte integer")
            b = data[i]
            i += 1
            n = (n << 7) | (b & 0x7F)
            if n > 0xFFFFFFFF:
                break
            if not b & 0x80:
                return n
        raise ValueError("WBXML multi-byte integer exceeds 32 bits")

    public_id = mb()
    public_id_index = mb() if public_id == 0 else None
    mb()  # charset
    sl = mb()
    if i + sl > len(data):
        raise ValueError("Truncated WBXML string table")
    if public_id_index is not None and public_id_index >= sl:
        raise ValueError("WBXML public ID is outside the string table")
    i += sl
    page = 0
    stack: list[Node] = []
    root = None
    while i < len(data):
        b = data[i]
        i += 1
        if b == 0x00:
            if i == len(data):
                raise ValueError("Truncated WBXML page switch")
            page = data[i]
            i += 1
        elif b == 0x01:
            if not stack:
                raise ValueError("Unexpected WBXML end tag")
            stack.pop()
        elif b in (0x03, 0xC3):
            if not stack:
                raise ValueError("WBXML data outside an element")
            if b == 0x03:
                j = data.find(b"\x00", i)
                if j == -1:
                    raise ValueError("Unterminated WBXML inline string")
                v: object = data[i:j].decode("utf-8", "replace")
                i = j + 1
            else:
                ln = mb()
                if i + ln > len(data):
                    raise ValueError("Truncated WBXML opaque data")
                v = data[i:i + ln]
                i += ln
            cur = stack[-1]
            if isinstance(v, str) and isinstance(cur.value, str):
                cur.value += v
            else:
                cur.value = v
        else:
            tok = b & 0x3F
            if tok < 0x05 or b & 0x80:
                raise ValueError(f"Unsupported WBXML token 0x{b:02x}")
            pname, tags = PAGES.get(page, (f"P{page}", {}))
            n = Node(f"{pname}:{tags.get(tok, f'T{tok:02x}')}")
            if stack:
                stack[-1].children.append(n)
            else:
                if root is not None:
                    raise ValueError("Multiple WBXML root elements")
                root = n
            if b & 0x40:
                stack.append(n)
    if stack:
        raise ValueError("Unclosed WBXML element")
    if root is None:
        raise ValueError("Missing WBXML root element")
    return root
