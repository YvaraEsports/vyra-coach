"""QuickLZ Level 1 entpacken – so komprimiert der TeamSpeak-Server lange Befehle (z. B. die Channelliste)."""
from __future__ import annotations

MAX_SIZE = 4 * 1024 * 1024  # mehr schickt kein Server; schützt vor absichtlich kaputten Paketen


def decompress(src: bytes) -> bytes:
    if len(src) < 3:
        raise ValueError("QuickLZ: zu kurz")
    flags = src[0]
    if (flags >> 2) & 3 != 1:
        raise ValueError("QuickLZ: nur Level 1")
    head = 9 if flags & 2 else 3
    if len(src) < head:
        raise ValueError("QuickLZ: Kopf fehlt")
    size = int.from_bytes(src[5:9], "little") if flags & 2 else src[2]
    if size > MAX_SIZE:
        raise ValueError("QuickLZ: zu groß")
    if not flags & 1:
        return bytes(src[head:head + size])
    out = bytearray()
    table = [0] * 4096
    pos, control, hashed = head, 1, 0

    def fill(end: int) -> None:
        nonlocal hashed
        while hashed < end:
            v = out[hashed] | out[hashed + 1] << 8 | out[hashed + 2] << 16
            table[((v >> 12) ^ v) & 4095] = hashed
            hashed += 1

    while len(out) < size:
        if control == 1:
            control = int.from_bytes(src[pos:pos + 4], "little")
            pos += 4
        if pos >= len(src):
            raise ValueError("QuickLZ: Daten abgeschnitten")
        if control & 1:
            control >>= 1
            a, b = src[pos], src[pos + 1]
            pos += 2
            n = a & 15
            if n:
                n += 2
            else:
                n = src[pos]
                pos += 1
            at = table[(a >> 4) | (b << 4)]
            start = len(out)
            if at >= start or start + n > size:
                raise ValueError("QuickLZ: ungültiger Verweis")
            for i in range(n):
                out.append(out[at + i])
            fill(start + 1)
            hashed = len(out)
        else:
            if len(out) >= size - 10:  # die letzten Bytes stehen immer unkomprimiert da
                while len(out) < size:
                    if control == 1:
                        pos += 4
                        control = 1 << 31
                    if pos >= len(src):
                        raise ValueError("QuickLZ: Daten abgeschnitten")
                    out.append(src[pos])
                    pos += 1
                    control >>= 1
                break
            control >>= 1
            out.append(src[pos])
            pos += 1
            fill(max(len(out) - 2, 0))
    return bytes(out)
