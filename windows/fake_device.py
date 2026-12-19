"""Device side of the usbmux protocol, for tests: answers the handshake and runs an
upper-casing echo service on port 62078. Small window to exercise flow control."""
import queue
import struct
import threading

import kgmux as m


class FakeTransport:
    def __init__(self, serial="00008110-001A2B3C4D5E6F70", win=8192):
        self.serial, self.pid, self.max_packet = serial, 0x12A8, 512
        self.config_info = "fake"
        self.q = queue.Queue()
        self.win = win
        self.dev_version = 0
        self.conns = {}  # sport -> dict(seq, ack)
        self.lock = threading.Lock()

    # host -> device
    def write(self, data):
        if not data:
            return
        with self.lock:
            proto, length = struct.unpack(">II", data[:8])
            hs = m.MUX_V2.size if self.dev_version >= 2 and proto != m.PROTO_VERSION else m.MUX_V1.size
            body = data[hs:]
            if proto == m.PROTO_VERSION:
                self._send(m.PROTO_VERSION, struct.pack(">III", 2, 0, 0), v1=True)
                self.dev_version = 2
            elif proto == m.PROTO_TCP:
                self._tcp(body)

    def _send(self, proto, payload, v1=False):
        if v1:
            self.q.put(m.MUX_V1.pack(proto, 8 + len(payload)) + payload)
        else:
            self.q.put(m.MUX_V2.pack(proto, 16 + len(payload), 0xFEEDFACE, 0, 0) + payload)

    def _th(self, c, sport, flags, data=b"", src=62078):
        th = m.TCP_HDR.pack(src, sport, c["seq"], c["ack"], 0x50, flags, self.win >> 8, 0, 0)
        # split into USB_MRU transfers like a real device
        pkt = m.MUX_V2.pack(m.PROTO_TCP, 16 + len(th) + len(data), 0xFEEDFACE, 0, 0) + th + data
        for i in range(0, len(pkt), m.USB_MRU):
            self.q.put(pkt[i:i + m.USB_MRU])

    def _tcp(self, body):
        sport, dport, seq, ack, _o, flags, win, _s, _u = m.TCP_HDR.unpack(body[:20])
        data = body[20:]
        if flags == m.TH_SYN:
            if dport != 62078:
                self._th({"seq": 0, "ack": 0}, sport, m.TH_RST, src=dport)
                return
            c = self.conns[sport] = {"seq": 0, "ack": 1}
            self._th(c, sport, m.TH_SYN | m.TH_ACK)
            c["seq"] = 1
        elif flags & m.TH_RST:
            self.conns.pop(sport, None)
        elif sport in self.conns and data:
            c = self.conns[sport]
            c["ack"] = (c["ack"] + len(data)) & 0xFFFFFFFF
            out = data.upper()
            for i in range(0, len(out), 30000):
                chunk = out[i:i + 30000]
                self._th(c, sport, m.TH_ACK, chunk)
                c["seq"] = (c["seq"] + len(chunk)) & 0xFFFFFFFF

    # device -> host
    def read(self):
        try:
            return self.q.get(timeout=0.5)
        except queue.Empty:
            return b""

    def close(self):
        pass
