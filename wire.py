"""Subset of FTD observed in the bundled CTP 6.7.13 Trader SDK."""

import struct
from dataclasses import dataclass

XMP = struct.Struct("!BBH")
FTDC = struct.Struct("!BBHIIHHI")
FIELD = struct.Struct("!HH")
MAX_FRAME = 4096
MAX_DECODED = 65535 + FTDC.size


async def read_frame(reader):
    kind, extension_length, body_length = XMP.unpack(await reader.readexactly(XMP.size))
    if extension_length == 1 or extension_length >= 128 or body_length > MAX_FRAME:
        raise ValueError("invalid XMP frame length")
    extension = await reader.readexactly(extension_length)
    body = await reader.readexactly(body_length)
    return kind, extension, body


def zero_decode(data):
    output = bytearray()
    remaining = iter(data)
    for byte in remaining:
        if byte == 0xe0:
            literal = next(remaining, None)
            if literal is None:
                raise ValueError("truncated zero-compression escape")
            output.append(literal)
        elif 0xe1 <= byte <= 0xef:
            output.extend(bytes(byte - 0xe0))
        else:
            output.append(byte)
        if len(output) > MAX_DECODED:
            raise ValueError("decoded FTDC size exceeds limit")
    return bytes(output)


@dataclass(frozen=True)
class Transaction:
    flags: int
    category: int
    series: int
    code: int
    sequence: int
    request_id: int
    fields: tuple[tuple[int, bytes], ...]

    @classmethod
    def decode(cls, body):
        if len(body) < 2 or body[0] != 1:
            raise ValueError("unsupported compression header")
        method = body[1]
        if method == 0:
            packet = body[2:]
        elif method == 3:
            packet = zero_decode(body[2:])
        else:
            raise ValueError(f"unsupported compression method {method}")
        if len(packet) < FTDC.size:
            raise ValueError("truncated FTDC header")
        flags, category, series, code, sequence, count, size, request_id = FTDC.unpack_from(packet)
        if len(packet) != FTDC.size + size:
            raise ValueError("invalid FTDC payload length")
        cursor = FTDC.size
        fields = []
        for _ in range(count):
            if cursor + FIELD.size > len(packet):
                raise ValueError("truncated field header")
            field_id, length = FIELD.unpack_from(packet, cursor)
            cursor += FIELD.size
            end = cursor + length
            if end > len(packet):
                raise ValueError("truncated field body")
            fields.append((field_id, packet[cursor:end]))
            cursor = end
        if cursor != len(packet):
            raise ValueError("unexpected FTDC trailing data")
        return cls(flags, category, series, code, sequence, request_id, tuple(fields))

    def encode(self):
        fields = b"".join(FIELD.pack(field_id, len(data)) + data for field_id, data in self.fields)
        packet = FTDC.pack(self.flags, self.category, self.series, self.code, self.sequence,
                           len(self.fields), len(fields), self.request_id) + fields
        body = b"\x01\x00" + packet
        if len(body) > MAX_FRAME:
            raise ValueError("XMP body exceeds limit")
        return XMP.pack(2, 0, len(body)) + body
