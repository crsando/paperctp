#!/usr/bin/env python3
"""Loopback CTP front used for protocol characterization."""

import argparse
import asyncio
import logging
import struct

from wire import Transaction, read_frame

HANDSHAKE_REQUEST = 0x3025
HANDSHAKE_RESPONSE = 0x3026
RESPONSE_INFO = 0x0000
ERROR_NO_FRONT_SIGNER = 9001


def reject_handshake(request):
    message = b"paperctp: no authorized front signer"
    response_info = struct.pack("!I81s", ERROR_NO_FRONT_SIGNER, message)
    return Transaction(request.flags, request.category, request.series, HANDSHAKE_RESPONSE,
                       0, request.request_id, ((RESPONSE_INFO, response_info),)).encode()


async def session(reader, writer):
    peer = writer.get_extra_info("peername")
    logging.info("connected %s", peer)
    try:
        while True:
            kind, extension, body = await asyncio.wait_for(read_frame(reader), timeout=20)
            if kind == 0 and not body:
                logging.info("XMP control frame, %d extension bytes", len(extension))
                continue
            if kind != 2:
                raise ValueError(f"unsupported XMP frame kind {kind}")
            request = Transaction.decode(body)
            logging.info("FTDC request 0x%04x request_id=%d fields=%s", request.code,
                         request.request_id, [(hex(i), len(data)) for i, data in request.fields])
            if request.code != HANDSHAKE_REQUEST:
                raise ValueError(f"unsupported FTDC request 0x{request.code:04x}")
            writer.write(reject_handshake(request))
            await writer.drain()
            logging.info("sent FTDC 0x%04x error=%d", HANDSHAKE_RESPONSE, ERROR_NO_FRONT_SIGNER)
    except asyncio.IncompleteReadError as error:
        if error.partial:
            logging.warning("truncated XMP frame from %s", peer)
    except ValueError as error:
        logging.warning("closing %s: %s", peer, error)
    except (asyncio.TimeoutError, ConnectionError):
        pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except ConnectionError:
            pass
        logging.info("disconnected %s", peer)


async def serve(port):
    server = await asyncio.start_server(session, "127.0.0.1", port)
    endpoint = server.sockets[0].getsockname()
    logging.info("listening on %s:%d", *endpoint)
    async with server:
        await server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18613)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        asyncio.run(serve(args.port))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
