"""MQTT packet construction: auth flags, keepalive, varint encoding."""

import os
import socket
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LIB = os.path.join(_ROOT, "lib")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

import esp32cam.mqtt as mqtt  # noqa: E402


class FakeCfg:
    def __init__(self, data):
        self._data = data

    def get(self, key, default=None):
        cur = self._data
        for part in key.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return default
        return cur


class TestEncodingHelpers(unittest.TestCase):
    def test_var_len_int(self):
        self.assertEqual(mqtt._var_len_int(0), b"\x00")
        self.assertEqual(mqtt._var_len_int(127), b"\x7f")
        self.assertEqual(mqtt._var_len_int(128), b"\x80\x01")
        self.assertEqual(mqtt._var_len_int(16383), b"\xff\x7f")
        self.assertEqual(mqtt._var_len_int(20480), b"\x80\xa0\x01")

    def test_utf8_len(self):
        self.assertEqual(mqtt._utf8_len("ab"), b"\x00\x02ab")
        self.assertEqual(mqtt._utf8_len(""), b"\x00\x00")

    def test_send_all_sends_everything(self):
        a, b = socket.socketpair()
        a.settimeout(2)
        b.settimeout(2)
        payload = b"x" * 20000
        mqtt._send_all(a, payload)
        a.close()
        received = b""
        while True:
            chunk = b.recv(4096)
            if not chunk:
                break
            received += chunk
        b.close()
        self.assertEqual(received, payload)


class TestConnectPacket(unittest.TestCase):
    def _packet(self, data):
        mgr = mqtt.MQTTManager(FakeCfg(data))
        return mgr, mgr._build_connect(int(data.get("mqtt", {})
                                            .get("keepalive", 60)))

    def test_flags_without_auth(self):
        _, pkt = self._packet({"mqtt": {"client_id": "esp32cam"}})
        # fixed header 0x10, then remaining length, then
        # \x00\x04MQTT \x05 \x02 <keepalive hi> <keepalive lo>
        self.assertEqual(pkt[0], 0x10)
        idx = pkt.find(b"MQTT")
        self.assertEqual(pkt[idx - 2:idx], b"\x00\x04")  # length-prefixed name
        self.assertEqual(pkt[idx + 4], 5)                # protocol level 5
        self.assertEqual(pkt[idx + 5], 0x02)             # clean start, NO auth bits
        self.assertEqual(pkt[idx + 6:idx + 8], b"\x00\x3c")  # keepalive 60
        # Maximum Packet Size property present
        self.assertIn(b"\x27\x00\x00\x50\x00", pkt)

    def test_flags_with_user_and_password(self):
        _, pkt = self._packet({"mqtt": {"client_id": "cam",
                                        "user": "bob",
                                        "password": "s3cret"}})
        self.assertIn(b"bob", pkt)
        self.assertIn(b"s3cret", pkt)
        # username flag (0x80) + password flag (0x40) + clean start (0x02)
        idx = pkt.find(b"MQTT")
        self.assertEqual(pkt[idx + 4 + 1], 0xC2)

    def test_password_without_user_gets_empty_username(self):
        _, pkt = self._packet({"mqtt": {"client_id": "cam",
                                        "user": "",
                                        "password": "pw"}})
        idx = pkt.find(b"MQTT")
        self.assertEqual(pkt[idx + 4 + 1], 0xC2)
        # payload starts with empty username: \x00\x00
        self.assertIn(b"\x00\x00\x00\x02pw", pkt)

    def test_keepalive_is_taken_from_config(self):
        _, pkt = self._packet({"mqtt": {"client_id": "cam",
                                        "keepalive": 120}})
        idx = pkt.find(b"MQTT")
        self.assertEqual(pkt[idx + 4 + 3], 120)

    def test_connect_packet_is_parseable(self):
        # remaining length must match the actual packet size
        _, pkt = self._packet({"mqtt": {"client_id": "esp32cam",
                                        "user": "u", "password": "p"}})
        i = 1
        rem = 0
        shift = 0
        while True:
            byte = pkt[i]
            rem |= (byte & 0x7F) << shift
            if not byte & 0x80:
                break
            i += 1
            shift += 7
        rest = pkt[i + 1:]
        self.assertEqual(len(rest), rem)


class TestRecvPacket(unittest.TestCase):
    def test_exact_reads(self):
        # the old code recv()'d a fixed byte count, leaving CONNACK
        # property bytes in the buffer; _recv_packet reads exactly one packet
        mgr = mqtt.MQTTManager(FakeCfg({"mqtt": {}}))
        a, b = socket.socketpair()
        a.settimeout(2)
        b.settimeout(2)
        mgr.sock = a
        b.sendall(b"\x20\x02\x00\x00" + b"TRAILING")
        first, body = mgr._recv_packet()
        self.assertEqual(first, b"\x20")
        self.assertEqual(body, b"\x00\x00")
        # the trailing bytes are still readable as the next packet's header
        nxt = a.recv(8)
        self.assertEqual(nxt, b"TRAILING")
        a.close()
        b.close()

    def test_multi_byte_remaining_length(self):
        mgr = mqtt.MQTTManager(FakeCfg({"mqtt": {}}))
        a, b = socket.socketpair()
        a.settimeout(2)
        b.settimeout(2)
        mgr.sock = a
        payload = b"q" * 300
        b.sendall(b"\x30" + mqtt._var_len_int(300) + payload)
        first, body = mgr._recv_packet()
        self.assertEqual(first, b"\x30")
        self.assertEqual(body, payload)
        a.close()
        b.close()


class TestPublishPacket(unittest.TestCase):
    def test_publish_once_builds_and_sends(self):
        mgr = mqtt.MQTTManager(FakeCfg({"mqtt": {}}))
        a, b = socket.socketpair()
        a.settimeout(2)
        b.settimeout(2)
        mgr.sock = a
        mgr.connected = True
        ok = mgr._publish_once("esp32cam/image", b"JPEGDATA", "image/jpeg")
        self.assertTrue(ok)
        a.close()
        received = b""
        while True:
            chunk = b.recv(4096)
            if not chunk:
                break
            received += chunk
        b.close()
        self.assertEqual(received[0], 0x30)  # PUBLISH QoS0, no retain
        self.assertIn(b"esp32cam/image", received)
        self.assertIn(b"image/jpeg", received)
        self.assertIn(b"JPEGDATA", received)

    def test_retain_flag(self):
        mgr = mqtt.MQTTManager(FakeCfg({"mqtt": {}}))
        a, b = socket.socketpair()
        a.settimeout(2)
        b.settimeout(2)
        mgr.sock = a
        mgr.connected = True
        mgr._publish_once("t", b"x", None, retain=True)
        a.close()
        head = b.recv(64)
        b.close()
        self.assertEqual(head[0], 0x31)  # retain bit set


if __name__ == "__main__":
    unittest.main()
