"""Small RFC 6455 server framing layer for the read-only dashboard stream."""
import struct

GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


def frame(payload: bytes, opcode: int = 1) -> bytes:
    size = len(payload)
    if size < 126:
        header = bytes((0x80 | opcode, size))
    elif size <= 65535:
        header = bytes((0x80 | opcode, 126)) + struct.pack('!H', size)
    else:
        header = bytes((0x80 | opcode, 127)) + struct.pack('!Q', size)
    return header + payload


class ProtocolError(ValueError):
    pass


def pop_control(buffer: bytearray):
    """Incremental masked client control parser; data messages aren't supported."""
    if len(buffer) < 2:
        return None
    first, second = buffer[:2]
    opcode, size = first & 15, second & 127
    if first & 0x70 or not first & 0x80 or not second & 0x80 or opcode not in (8, 9, 10) or size > 125:
        raise ProtocolError('invalid or unsupported client frame')
    if len(buffer) < 6 + size:
        return None
    mask = buffer[2:6]
    payload = bytes(v ^ mask[i % 4] for i, v in enumerate(buffer[6:6 + size]))
    del buffer[:6 + size]
    if opcode == 8:
        if len(payload) == 1:
            raise ProtocolError('invalid close payload')
        if payload:
            code = struct.unpack('!H', payload[:2])[0]
            if code not in (1000, 1001, 1002, 1003, 1007, 1008, 1009, 1010, 1011, 1012, 1013, 1014) and not 3000 <= code <= 4999:
                raise ProtocolError('invalid close code')
            try:
                payload[2:].decode('utf-8')
            except UnicodeDecodeError as exc:
                raise ProtocolError('invalid close reason') from exc
    return opcode, payload
