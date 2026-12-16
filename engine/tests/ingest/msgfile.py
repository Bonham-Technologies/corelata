"""Outlook .msg files built in code for the MSG ingestor's tests (CRL-164): a small compound file
writer (MS-CFB version 3: 512-byte sectors, streams under 4,096 bytes in the mini stream) and the
MS-OXMSG layout of a message's properties, so no binary fixture is checked in."""

import struct

SECTOR, MINI_SECTOR, CUTOFF = 512, 64, 4096
FREE, END, FAT_SECTOR, NONE = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFD, 0xFFFFFFFF
MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

# Property tags (id << 16 | type) the tests use.
SUBJECT = 0x0037001F
SUBJECT_8 = 0x0037001E
MESSAGE_CLASS = 0x001A001F
BODY = 0x1000001F
BODY_8 = 0x1000001E
BODY_HTML = 0x10130102
BODY_HTML_TEXT = 0x1013001F
TRANSPORT_HEADERS = 0x007D001F
SENT_REPRESENTING_NAME = 0x0042001F
SENT_REPRESENTING_SMTP = 0x5D02001F
SENT_REPRESENTING_ADDRESS = 0x0065001F
SENDER_NAME = 0x0C1A001F
SENDER_ADDRESS = 0x0C1F001F
CLIENT_SUBMIT_TIME = 0x00390040
DELIVERY_TIME = 0x0E060040
MESSAGE_CODEPAGE = 0x3FFD0003
INTERNET_CPID = 0x3FDE0003
ATTACH_LONG_FILENAME = 0x3707001F
ATTACH_FILENAME = 0x3704001F
ATTACH_FILENAME_8 = 0x3704001E
DISPLAY_NAME = 0x3001001F
ATTACH_METHOD = 0x37050003
ATTACH_MIME_TAG = 0x370E001F
ATTACH_CONTENT_ID = 0x3712001F
ATTACHMENT_HIDDEN = 0x7FFE000B

_FIXED = {0x0003: "<i", 0x000B: "<H", 0x0040: "<q"}


def filetime(year: int, month: int, day: int) -> int:
    """Noon UTC on that day as a FILETIME."""
    from datetime import UTC, datetime

    delta = datetime(year, month, day, 12, tzinfo=UTC) - datetime(1601, 1, 1, tzinfo=UTC)
    return (delta.days * 86_400 + delta.seconds) * 10_000_000


def _ceil(n: int, size: int) -> int:
    return -(-n // size)


def compound_file(tree: dict) -> bytes:
    """A compound file holding `tree`: a dict of names to bytes (a stream) or to a dict (a
    storage)."""
    entries: list[dict] = []

    def add(name: str, node) -> int:
        index = len(entries)
        entry = {"name": name, "left": NONE, "right": NONE, "child": NONE, "start": END, "size": 0}
        entries.append(entry)
        if isinstance(node, dict):
            entry["type"], entry["data"] = 1, None
            kids = [add(k, v) for k, v in node.items()]
            entry["child"] = _siblings(entries, kids)
        else:
            entry["type"], entry["data"] = 2, bytes(node)
        return index

    add("Root Entry", tree)
    entries[0]["type"] = 5

    mini, minifat = bytearray(), []
    big: list[dict] = []
    for entry in entries:
        data = entry["data"]
        if not data:
            continue
        entry["size"] = len(data)
        if len(data) < CUTOFF:
            first = len(minifat)
            count = _ceil(len(data), MINI_SECTOR)
            minifat += [first + i + 1 for i in range(count - 1)] + [END]
            mini += data.ljust(count * MINI_SECTOR, b"\0")
            entry["start"] = first
        else:
            big.append(entry)

    n_dir = _ceil(len(entries), 4)
    n_minifat = _ceil(len(minifat) * 4, SECTOR)
    n_mini = _ceil(len(mini), SECTOR)
    n_big = sum(_ceil(e["size"], SECTOR) for e in big)
    rest = n_dir + n_minifat + n_mini + n_big
    n_fat = 1
    while n_fat * (SECTOR // 4) < n_fat + rest:
        n_fat += 1
    assert n_fat <= 109

    fat = [FAT_SECTOR] * n_fat
    next_sector = n_fat

    def chain(count: int) -> int:
        nonlocal next_sector
        first = next_sector
        fat.extend([first + i + 1 for i in range(count - 1)] + [END])
        next_sector += count
        return first

    dir_start = chain(n_dir)
    minifat_start = chain(n_minifat) if n_minifat else END
    if n_mini:
        entries[0]["start"] = chain(n_mini)
        entries[0]["size"] = len(mini)
    body = bytearray()
    for entry in big:
        entry["start"] = chain(_ceil(entry["size"], SECTOR))
        body += entry["data"].ljust(_ceil(entry["size"], SECTOR) * SECTOR, b"\0")
    fat += [FREE] * (n_fat * (SECTOR // 4) - len(fat))

    directory = b"".join(_direntry(e) for e in entries)
    directory = directory.ljust(n_dir * SECTOR, b"\0")
    # an unused directory entry has no siblings and no child
    for i in range(len(entries), n_dir * 4):
        off = i * 128
        directory = (
            directory[: off + 68] + struct.pack("<III", NONE, NONE, NONE) + directory[off + 80 :]
        )

    header = struct.pack(
        "<8s16sHHHHH6sIIIIIIIII",
        MAGIC,
        b"\0" * 16,
        0x3E,
        3,
        0xFFFE,
        9,
        6,
        b"\0" * 6,
        0,
        n_fat,
        dir_start,
        0,
        CUTOFF,
        minifat_start,
        n_minifat,
        END,
        0,
    )
    header += struct.pack("<109I", *(list(range(n_fat)) + [FREE] * (109 - n_fat)))
    minifat_bytes = struct.pack(f"<{len(minifat)}I", *minifat) if minifat else b""
    minifat_bytes += struct.pack("<I", FREE) * ((n_minifat * SECTOR - len(minifat_bytes)) // 4)
    return (
        header
        + struct.pack(f"<{len(fat)}I", *fat)
        + directory
        + minifat_bytes
        + bytes(mini).ljust(n_mini * SECTOR, b"\0")
        + bytes(body)
    )


def _siblings(entries: list[dict], kids: list[int]) -> int:
    """A balanced tree of a storage's children, ordered as MS-CFB orders names; its root."""
    ordered = sorted(kids, key=lambda i: (len(entries[i]["name"]), entries[i]["name"].upper()))

    def build(part: list[int]) -> int:
        if not part:
            return NONE
        mid = len(part) // 2
        entries[part[mid]]["left"] = build(part[:mid])
        entries[part[mid]]["right"] = build(part[mid + 1 :])
        return part[mid]

    return build(ordered)


def _direntry(entry: dict) -> bytes:
    name = (entry["name"] + "\0").encode("utf-16-le")
    return struct.pack(
        "<64sHBBIII16sIQQIII",
        name,
        len(name),
        entry["type"],
        1,  # black
        entry["left"],
        entry["right"],
        entry["child"],
        b"\0" * 16,
        0,
        0,
        0,
        entry["start"] if entry["type"] != 1 else 0,
        entry["size"],
        0,
    )


def _object(props: dict, header_size: int) -> dict:
    """A property object's streams: variable-size values in their own streams, fixed-size ones
    in the properties stream after a header of `header_size` bytes."""
    tree: dict = {}
    fixed = bytearray(header_size)
    for tag, value in props.items():
        kind = tag & 0xFFFF
        if kind in _FIXED:
            fixed += struct.pack("<II", tag, 0) + struct.pack(_FIXED[kind], value).ljust(8, b"\0")
        else:
            data = value.encode("utf-16-le") if isinstance(value, str) else value
            tree[f"__substg1.0_{tag:08X}"] = data
    tree["__properties_version1.0"] = bytes(fixed)
    return tree


def message(props: dict, attachments: list[dict] = (), *, extra: dict | None = None) -> bytes:
    """An Outlook message: `props` by tag (a str for a Unicode string, bytes for a string8 or
    binary value, an int for a fixed-size one); each attachment a dict of its own properties,
    with an optional `embedded` dict of the attached item's."""
    tree = _object(props, 32)
    for n, att in enumerate(attachments):
        att = dict(att)
        embedded = att.pop("embedded", None)
        storage = _object(att, 8)
        if embedded is not None:
            storage["__substg1.0_3701000D"] = _object(embedded, 24)
        tree[f"__attach_version1.0_#{n:08X}"] = storage
    tree.update(extra or {})
    return compound_file(tree)
