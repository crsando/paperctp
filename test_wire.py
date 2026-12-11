import asyncio
import unittest

from paperctp import ERROR_NO_FRONT_SIGNER, reject_handshake, session
from wire import Transaction, read_frame, zero_decode

# First two loopback frames captured from macOS CTP 6.7.13.
CLIENT_HELLO = bytes.fromhex(
    "00 06 00 00 07 04 00 00 00 27 02 00 00 21 01 03 34 4c e4 30 25 e5 01 e1 23"
    " e4 40 32 e1 1f 41 50 49 5f 32 30 31 37 31 32 30 37 5f 56 31 ef e1"
)


class WireTest(unittest.IsolatedAsyncioTestCase):
    async def test_fragmented_connection(self):
        async with await asyncio.start_server(session, "127.0.0.1", 0) as server:
            host, port = server.sockets[0].getsockname()
            reader, writer = await asyncio.open_connection(host, port)
            try:
                for part in (CLIENT_HELLO[:3], CLIENT_HELLO[3:13], CLIENT_HELLO[13:]):
                    writer.write(part)
                    await writer.drain()
                    await asyncio.sleep(0)
                kind, extension, body = await asyncio.wait_for(read_frame(reader), 2)
                self.assertEqual((kind, extension), (2, b""))
                response = Transaction.decode(body)
                self.assertEqual(response.code, 0x3026)
                self.assertEqual(len(response.fields), 1)
                field_id, info = response.fields[0]
                self.assertEqual(field_id, 0)
                self.assertEqual(int.from_bytes(info[:4], "big"), ERROR_NO_FRONT_SIGNER)
                self.assertEqual(info[4:].split(b"\0", 1)[0], b"paperctp: no authorized front signer")
            finally:
                writer.close()
                await writer.wait_closed()

    def test_captured_handshake(self):
        request = Transaction.decode(CLIENT_HELLO[14:])
        self.assertEqual(request.code, 0x3025)
        self.assertEqual(len(request.fields), 1)
        field_id, version = request.fields[0]
        self.assertEqual(field_id, 0x4032)
        self.assertEqual(version.rstrip(b"\0"), b"API_20171207_V1")

    def test_request_id_is_preserved(self):
        request = Transaction(0x34, 0x4c, 0, 0x3025, 0, 42, ())
        response = Transaction.decode(reject_handshake(request)[4:])
        self.assertEqual(response.request_id, 42)

    def test_malformed_payloads(self):
        with self.assertRaisesRegex(ValueError, "truncated zero-compression escape"):
            zero_decode(b"\xe0")
        with self.assertRaisesRegex(ValueError, "invalid FTDC payload length"):
            Transaction.decode(CLIENT_HELLO[14:-1])
        self.assertEqual(zero_decode(b"\xe0\xe1\xe2"), b"\xe1\x00\x00")
