"""Outlook .msg files built in code for the MSG ingestor's tests (CRL-164): a small compound file
writer (MS-CFB version 3: 512-byte sectors, streams under 4,096 bytes in the mini stream) and the
MS-OXMSG layout of a message's properties, so no binary fixture is checked in. It ships in the
package so the app image's office smoke test can build a message too (CRL-258), as
`corelata.testing.pdf` builds a PDF. `compress_rtf` writes an MS-OXRTFCP compressed RTF body and
`wide_directory` a hostile file of many empty streams."""

import struct
import zlib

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
ATTACH_DATA = 0x37010102
RTF_COMPRESSED = 0x10090102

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
    # In document order, as a recursive walk would add them, but in a loop: a test's chain of
    # attached messages is nested deeper than Python's recursion limit.
    pending: list[tuple[str, object, int | None]] = [("Root Entry", tree, None)]
    kids: dict[int, list[int]] = {}
    while pending:
        name, node, parent = pending.pop()
        index = len(entries)
        entry = {"name": name, "left": NONE, "right": NONE, "child": NONE, "start": END, "size": 0}
        entries.append(entry)
        if parent is not None:
            kids[parent].append(index)
        if isinstance(node, dict):
            entry["type"], entry["data"] = 1, None
            kids[index] = []
            pending.extend((k, v, index) for k, v in reversed(node.items()))
        else:
            entry["type"], entry["data"] = 2, bytes(node)
    for index, children in kids.items():
        entries[index]["child"] = _siblings(entries, children)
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


def _attachments(tree: dict, attachments) -> None:
    for n, att in enumerate(attachments):
        att = dict(att)
        embedded = att.pop("embedded", None)
        storage = _object(att, 8)
        if embedded is not None:
            embedded = dict(embedded)
            inner = embedded.pop("attachments", ())
            item = _object(embedded, 24)
            _attachments(item, inner)
            storage["__substg1.0_3701000D"] = item
        tree[f"__attach_version1.0_#{n:08X}"] = storage


def message(props: dict, attachments: list[dict] = (), *, extra: dict | None = None) -> bytes:
    """An Outlook message: `props` by tag (a str for a Unicode string, bytes for a string8 or
    binary value, an int for a fixed-size one); each attachment a dict of its own properties,
    with an optional `embedded` dict of the attached item's, which may hold `attachments` of its
    own."""
    tree = _object(props, 32)
    _attachments(tree, attachments)
    tree.update(extra or {})
    return compound_file(tree)


# MS-OXRTFCP 2.1.3.1.1: what the compressor's dictionary holds before the first byte.
RTF_PREBUF = (
    b"{\\rtf1\\ansi\\mac\\deff0\\deftab720{\\fonttbl;}{\\f0\\fnil \\froman \\fswiss "
    b"\\fmodern \\fscript \\fdecor MS Sans SerifSymbolArialTimes New RomanCourier"
    b"{\\colortbl\\red0\\green0\\blue0\r\n\\par \\pard\\plain\\f0\\fs20\\b\\i\\u\\tab\\tx"
)


def rtf_crc(data: bytes) -> int:
    """MS-OXRTFCP's CRC: CRC-32's table with no inversion before or after."""
    return zlib.crc32(data, 0xFFFFFFFF) ^ 0xFFFFFFFF


def compress_rtf(raw: bytes) -> bytes:
    """`raw` as an LZFu compressed RTF stream (MS-OXRTFCP), greedily matched against what the
    dictionary holds; a match never overlaps the bytes it writes."""
    ring = bytearray(RTF_PREBUF.ljust(4096, b"\0"))
    write, filled = len(RTF_PREBUF), len(RTF_PREBUF)
    body = bytearray()
    i, done = 0, False
    while not done:
        flags, group = 0, bytearray()
        for bit in range(8):
            if i >= len(raw):  # the end: a reference to where the next byte would be written
                flags |= 1 << bit
                group += struct.pack(">H", write << 4)
                done = True
                break
            best = None
            for length in range(min(17, len(raw) - i), 1, -1):
                at = ring.find(raw[i : i + length], 0, filled)
                while at >= 0 and (at <= write < at + length or write <= at < write + length):
                    at = ring.find(raw[i : i + length], at + 1, filled)
                if at >= 0:
                    best = (at, length)
                    break
            taken = raw[i : i + best[1]] if best else raw[i : i + 1]
            if best:
                flags |= 1 << bit
                group += struct.pack(">H", best[0] << 4 | (best[1] - 2))
            else:
                group += taken
            for byte in taken:
                ring[write] = byte
                write = (write + 1) % 4096
            filled = min(4096, filled + len(taken))
            i += len(taken)
        body += bytes([flags]) + group
    return struct.pack("<II4sI", len(body) + 12, len(raw), b"LZFu", rtf_crc(bytes(body))) + body


def wide_directory(streams: int) -> bytes:
    """A compound file of 4,096-byte sectors whose root holds `streams` empty streams and nothing
    else: a directory of `streams + 1` entries, every one of them reachable."""
    sector = 4096
    entries = [
        {"name": "Root Entry", "type": 5, "child": NONE, "start": END, "size": 0},
        *(
            {"name": f"s{i:07d}", "type": 2, "child": NONE, "start": END, "size": 0}
            for i in range(streams)
        ),
    ]
    for entry in entries:
        entry["left"] = entry["right"] = NONE
    entries[0]["child"] = _siblings(entries, list(range(1, streams + 1)))
    n_dir = _ceil(len(entries), sector // 128)
    n_fat = _ceil(n_dir + _ceil(n_dir, sector // 4), sector // 4)
    assert n_fat <= 109
    fat = [FAT_SECTOR] * n_fat + [n_fat + i + 1 for i in range(n_dir - 1)] + [END]
    fat += [FREE] * (n_fat * (sector // 4) - len(fat))
    header = struct.pack(
        "<8s16sHHHHH6sIIIIIIIII",
        MAGIC,
        b"\0" * 16,
        0x3E,
        4,
        0xFFFE,
        12,
        6,
        b"\0" * 6,
        n_dir,
        n_fat,
        n_fat,
        0,
        CUTOFF,
        END,
        0,
        END,
        0,
    )
    header += struct.pack("<109I", *(list(range(n_fat)) + [FREE] * (109 - n_fat)))
    directory = b"".join(_direntry(e) for e in entries).ljust(n_dir * sector, b"\0")
    return header.ljust(sector, b"\0") + struct.pack(f"<{len(fat)}I", *fat) + directory
