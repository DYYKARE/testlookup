"""An uploaded ZIP is refused by its entry count before ``zipfile`` builds the entry list.

A 47 MB upload that lists a million entries was refused only after several
seconds and some 450 MB, because the limit was checked on the list ``zipfile``
had already built. An encrypted or damaged member surfaced as a bare
``RuntimeError`` / ``zlib.error``, and ``..\\..\\x`` passed the path check.
"""

from __future__ import annotations

import io
import struct
import time
import tracemalloc
import zipfile

import pytest

from app.services.safe_archive import UnsafeZipError, safe_extract_zip, scan_zip

LIMITS = dict(max_total=10**8, max_entries=5000, max_entry=10**7, max_ratio=1000)


def _directory_only_archive(entries: int, declared: int) -> bytes:
    """A central directory of ``entries`` empty-named headers and an EOCD that declares ``declared``."""
    header = struct.pack(
        "<4s4B4HL2L5H2L", b"PK\x01\x02", 20, 0, 20, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0
    )
    assert len(header) == 46
    directory = header * entries
    eocd = struct.pack(
        "<4s4H2LH", b"PK\x05\x06", 0, 0, min(declared, 0xFFFF), min(declared, 0xFFFF),
        min(len(directory), 0xFFFFFFFF), 0, 0,
    )
    return directory + eocd


def _archive(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buffer.getvalue()


@pytest.mark.parametrize("declared", [1_000_000, 1])
def test_a_million_entry_directory_is_refused_quickly_and_cheaply(declared: int) -> None:
    raw = _directory_only_archive(1_000_000, declared)
    tracemalloc.start()
    started = time.perf_counter()
    with pytest.raises(UnsafeZipError) as caught:
        safe_extract_zip(raw, **LIMITS)
    elapsed = time.perf_counter() - started
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert caught.value.code == "too_many_entries"
    assert elapsed < 0.5
    assert peak < 20 * 1024 * 1024


def test_the_streaming_scan_refuses_it_the_same_way_and_keeps_its_position() -> None:
    source = io.BytesIO(_directory_only_archive(200_000, 3))
    with pytest.raises(UnsafeZipError) as caught:
        scan_zip(source, **LIMITS)
    assert caught.value.code == "too_many_entries"
    assert source.tell() == 0


def test_an_ordinary_archive_is_read_as_before() -> None:
    members = {f"allure-results/{n}-result.json": b'{"n": %d}' % n for n in range(300)}
    assert safe_extract_zip(_archive(members), **LIMITS) == members
    assert len(scan_zip(io.BytesIO(_archive(members)), **LIMITS)) == 300


def test_an_archive_behind_other_bytes_is_still_read() -> None:
    raw = b"#!/bin/sh\nexit 0\n" + _archive({"a.json": b"{}"})
    assert safe_extract_zip(raw, **LIMITS) == {"a.json": b"{}"}


def test_a_zip64_archive_is_counted() -> None:
    raw = _archive({f"r/{n}.json": b"" for n in range(66_000)})
    assert len(safe_extract_zip(raw, **{**LIMITS, "max_entries": 70_000})) == 66_000
    with pytest.raises(UnsafeZipError) as caught:
        safe_extract_zip(raw, **LIMITS)
    assert caught.value.code == "too_many_entries"


def test_an_encrypted_member_is_a_bad_zip() -> None:
    raw = bytearray(_archive({"a.json": b'{"k": "v"}' * 20}))
    for signature, flag_offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        at = raw.find(signature)
        raw[at + flag_offset] |= 0x1
    with pytest.raises(UnsafeZipError) as caught:
        safe_extract_zip(bytes(raw), **LIMITS)
    assert caught.value.code == "bad_zip"


def test_a_damaged_member_is_a_bad_zip() -> None:
    raw = bytearray(_archive({"a.json": bytes(range(256)) * 40}))
    data_at = raw.find(b"a.json") + len(b"a.json")
    raw[data_at : data_at + 16] = b"\xff" * 16
    with pytest.raises(UnsafeZipError) as caught:
        safe_extract_zip(bytes(raw), **LIMITS)
    assert caught.value.code == "bad_zip"
    assert "ZipInfo" not in caught.value.message


@pytest.mark.parametrize("name", ["..\\..\\x.xml", "a\\..\\..\\x.xml", "..\\x"])
def test_backslash_traversal_is_an_unsafe_path(name: str) -> None:
    with pytest.raises(UnsafeZipError) as caught:
        safe_extract_zip(_archive({name: b"x"}), **LIMITS)
    assert caught.value.code == "unsafe_path"


def test_a_backslash_separated_name_from_a_windows_archiver_is_kept() -> None:
    out = safe_extract_zip(_archive({"allure-results\\a-result.json": b"{}"}), **LIMITS)
    assert list(out.values()) == [b"{}"]
