#!/usr/bin/env python3
"""Require successful upstream resolution over both client DNS transports."""
import socket
import struct
import sys

for kind in (socket.SOCK_DGRAM, socket.SOCK_STREAM):
    query = struct.pack('!6H', 12345, 256, 1, 0, 0, 0) + b'\x07example\x03com\0' + struct.pack('!HH', 1, 1)
    with socket.socket(socket.AF_INET, kind) as client:
        client.settimeout(15)
        client.connect(('127.0.0.1', int(sys.argv[1])))
        client.sendall(struct.pack('!H', len(query)) + query if kind == socket.SOCK_STREAM else query)
        if kind == socket.SOCK_STREAM:
            def exact(size):
                data = b''
                while len(data) < size:
                    part = client.recv(size - len(data))
                    if not part:
                        raise RuntimeError('Unexpected EOF in DNS response')
                    data += part
                return data
            reply = exact(struct.unpack('!H', exact(2))[0])
        else:
            reply = client.recv(4096)
        if len(reply) < 12 or reply[3] & 15 or struct.unpack('!H', reply[6:8])[0] == 0:
            raise SystemExit('AdGuard upstream resolution failed')
print('UDP and TCP DNS resolution successful')
