"""Bounded image and font checks on committed blobs. Never decode, render or execute them."""

from dataclasses import dataclass, field
from pathlib import PurePosixPath

# Minimum header length and accepted magic bytes. These are consistency checks, not full parsers.
_HEADERS = {
    ".png": (33, (b"\x89PNG\r\n\x1a\n",)),
    ".jpg": (4, (b"\xff\xd8\xff",)),
    ".jpeg": (4, (b"\xff\xd8\xff",)),
    ".gif": (13, (b"GIF87a", b"GIF89a")),
    ".webp": (20, (b"RIFF",)),
    ".bmp": (14, (b"BM",)),
    ".ico": (22, (b"\0\0\x01\0",)),
    ".woff": (44, (b"wOFF",)),
    ".woff2": (48, (b"wOF2",)),
    ".ttf": (12, (b"\0\x01\0\0", b"true")),
    ".otf": (12, (b"OTTO", b"\0\x01\0\0")),
    ".ttc": (12, (b"ttcf",)),
}
_END_MARKERS = {
    ".png": b"\0\0\0\0IEND\xaeB\x60\x82",
    ".jpg": b"\xff\xd9",
    ".jpeg": b"\xff\xd9",
}
_CODE = (b"\x7fELF", b"MZ", b"#!", b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf")
_RULES = {
    "ASSET-CODE": ("high", "Executable header in an image or font. Verify the source before using it."),
    "ASSET-HEADER": ("medium", "File header does not match the extension. Check the original asset."),
    "ASSET-SIZE": ("medium", "File length is inconsistent with the format. Check for damage or extra data."),
    "ASSET-LIMIT": ("low", "Asset exceeds the scan size limit. Inspect it separately."),
    "ASSET-MODE": (
        "low",
        "Image or font is marked executable in Git. Review its mode and remove execute permission.",
    ),
}


def _webp_issue(data: bytes) -> str | None:
    if data[8:12] != b"WEBP" or data[12:16] not in (b"VP8 ", b"VP8L", b"VP8X"):
        return "ASSET-HEADER"
    if int.from_bytes(data[4:8], "little") + 8 != len(data):
        return "ASSET-SIZE"
    return None


def _issue(ext: str, data: bytes) -> str | None:
    minimum, prefixes = _HEADERS[ext]
    if data.startswith(_CODE):
        return "ASSET-CODE"
    if not data.startswith(prefixes):
        return "ASSET-HEADER"
    if len(data) < minimum:
        return "ASSET-SIZE"
    if ext == ".png" and data[8:16] != b"\0\0\0\rIHDR":
        return "ASSET-HEADER"
    end = _END_MARKERS.get(ext)
    if end and (len(data) < minimum + len(end) or not data.endswith(end)):
        return "ASSET-SIZE"
    if ext == ".webp":
        return _webp_issue(data)
    if ext in {".woff", ".woff2"} and int.from_bytes(data[8:12], "big") != len(data):
        return "ASSET-SIZE"
    return None


@dataclass
class AssetChecks:
    checked: int = 0
    issues: list[tuple[str, str]] = field(default_factory=list)

    def inspect(self, path: str, executable: bool, data: bytes | None):
        """A missing blob denotes an oversize entry. Count only inspected headers as checked."""
        ext = PurePosixPath(path).suffix.lower()
        if ext not in _HEADERS:
            return
        if executable:
            self.issues.append((path, "ASSET-MODE"))
        if data is None:
            self.issues.append((path, "ASSET-LIMIT"))
            return
        self.checked += 1
        if rule := _issue(ext, data):
            self.issues.append((path, rule))

    def findings(self, location):
        for path, rule in self.issues:
            severity, title = _RULES[rule]
            yield {
                "kind": "asset",
                "severity": severity,
                "rule": rule,
                "title": title,
                "path": location(path),
                "line": None,
            }
