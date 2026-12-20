"""Tiny usbmuxd for Windows with no Apple software.

Talks to the iPhone's "Apple USB Multiplexor" interface through the libusb-win32 filter driver (pyusb,
libusb0 backend) and serves the usbmuxd plist protocol on 127.0.0.1:27116, so pymobiledevice3 works
unchanged (set USBMUXD_SOCKET_ADDRESS=127.0.0.1:27116).

Protocol follows libimobiledevice/usbmuxd src/device.c (GPL): version handshake, v2 mux headers
(magic 0xfeedface + seq numbers), and a minimal TCP over the mux.

Only what pairing and backup need: ReadBUID, ListDevices, Listen, Connect, Read/Save/DeletePairRecord.
"""
import logging
import plistlib
import socket
import struct
import threading
import time
import uuid
from pathlib import Path

log = logging.getLogger("kgmux")

APPLE_VID = 0x05AC
PID_LOW, PID_HIGH = 0x1290, 0x12BF
IF_CLASS, IF_SUBCLASS, IF_PROTO = 255, 254, 2
USB_MRU = 16384
USB_MTU = 3 * 16384
DEV_MRU = 65536

PROTO_VERSION, PROTO_CONTROL, PROTO_SETUP, PROTO_TCP = 0, 1, 2, 6
TH_FIN, TH_SYN, TH_RST, TH_PUSH, TH_ACK = 0x01, 0x02, 0x04, 0x08, 0x10
TCP_HDR = struct.Struct(">HHIIBBHHH")  # sport dport seq ack off flags win sum urp (20 bytes)
MUX_V1 = struct.Struct(">II")
MUX_V2 = struct.Struct(">IIIHH")
TX_WIN = 131072

RESULT_OK, RESULT_BADCOMMAND, RESULT_BADDEV, RESULT_CONNREFUSED = 0, 1, 2, 3


# ------------------------------------------------------------------ USB transport

class UsbTransport:
    """pyusb on the libusb0 (libusb-win32) backend. read() returns one USB transfer's bytes."""

    def __init__(self, dll_path=None, config_value=None):
        import usb.core
        import usb.util
        self.usb, self.util = usb, usb.util
        backend = None
        if dll_path:
            import usb.backend.libusb0 as libusb0
            backend = libusb0.get_backend(find_library=lambda _: str(dll_path))
            if backend is None:
                raise RuntimeError(f"libusb0 backend did not load ({dll_path})")
        devs = [d for d in usb.core.find(find_all=True, backend=backend)
                if d.idVendor == APPLE_VID and PID_LOW <= d.idProduct <= PID_HIGH]
        if not devs:
            raise RuntimeError("No iPhone reachable through the USB filter driver. Is the driver installed, "
                               "the cable plugged in and the phone unlocked?")
        self.dev = d = devs[0]
        self.pid = d.idProduct
        log.info("found %04x:%04x, %d configuration(s)", d.idVendor, d.idProduct, d.bNumConfigurations)
        self.serial = self._serial(d)
        log.info("serial read (%d chars): %s", len(self.serial), self.serial)
        for c in d:
            log.info("config %d: %s", c.bConfigurationValue,
                     [(i.bInterfaceNumber, i.bInterfaceClass, i.bInterfaceSubClass, i.bInterfaceProtocol) for i in c])
        cfg = self._find_mux_config(config_value)
        if cfg is None:
            raise RuntimeError("The iPhone has no USB configuration with the multiplexor interface")
        cur = None
        try:
            cur = d.get_active_configuration().bConfigurationValue
        except Exception:
            pass
        self.config_info = f"active config {cur}, mux in config {cfg.bConfigurationValue}"
        if cur != cfg.bConfigurationValue:
            log.info("switching USB configuration %s -> %s", cur, cfg.bConfigurationValue)
            d.set_configuration(cfg.bConfigurationValue)
            cfg = d.get_active_configuration()
        intf = next(i for i in cfg if (i.bInterfaceClass, i.bInterfaceSubClass, i.bInterfaceProtocol)
                    == (IF_CLASS, IF_SUBCLASS, IF_PROTO))
        self.intf = intf.bInterfaceNumber
        log.info("claiming interface %d", self.intf)
        self.util.claim_interface(d, self.intf)
        eps = list(intf)
        self.ep_in = next(e for e in eps if self.util.endpoint_direction(e.bEndpointAddress) == self.util.ENDPOINT_IN)
        self.ep_out = next(e for e in eps if self.util.endpoint_direction(e.bEndpointAddress) == self.util.ENDPOINT_OUT)
        self.max_packet = self.ep_out.wMaxPacketSize or 512
        log.info("endpoints in=0x%02x out=0x%02x max_packet=%d", self.ep_in.bEndpointAddress,
                 self.ep_out.bEndpointAddress, self.max_packet)
        self._wlock = threading.Lock()

    @staticmethod
    def _serial(d):
        import usb.util
        s = usb.util.get_string(d, d.iSerialNumber) or ""
        # some iPhones pad the USB serial with NUL/control bytes (seen: 24 hex + 16 padding)
        s = "".join(ch for ch in s.split("\x00")[0] if ch.isprintable()).strip()
        if len(s) == 24:  # newer devices: insert the dash, as usbmuxd does
            s = s[:8] + "-" + s[8:]
        return s

    def _find_mux_config(self, want=None):
        best = None
        for cfg in self.dev:
            for i in cfg:
                if (i.bInterfaceClass, i.bInterfaceSubClass, i.bInterfaceProtocol) == (IF_CLASS, IF_SUBCLASS, IF_PROTO):
                    if want and cfg.bConfigurationValue == want:
                        return cfg
                    if best is None or cfg.bConfigurationValue > best.bConfigurationValue:
                        best = cfg
        return best

    def write(self, data: bytes):
        with self._wlock:
            self.ep_out.write(data, timeout=5000)
            if len(data) % self.max_packet == 0:
                self.ep_out.write(b"", timeout=1000)  # zero-length packet

    def read(self) -> bytes:
        while True:
            try:
                return bytes(self.ep_in.read(USB_MRU, timeout=1000))
            except self.usb.core.USBTimeoutError:
                continue
            except self.usb.core.USBError as e:
                if "timeout" in str(e).lower():
                    continue
                raise

    def close(self):
        try:
            self.util.release_interface(self.dev, self.intf)
            self.util.dispose_resources(self.dev)
        except Exception:
            pass


# ------------------------------------------------------------------ mux over USB

class MuxConn:
    def __init__(self, dev, sport, dport):
        self.dev, self.sport, self.dport = dev, sport, dport
        self.tx_seq = 0
        self.tx_ack = 0
        self.rx_seq = 0
        self.rx_ack = 0
        self.rx_win = 0
        self.state = "connecting"
        self.established = threading.Event()
        self.cond = threading.Condition()
        self.slock = threading.Lock()  # keeps seq/ack and the packet that carries them together
        self.client = None
        self.max_payload = USB_MTU - MUX_V2.size - TCP_HDR.size

    def send_tcp(self, flags, data=b""):
        th = TCP_HDR.pack(self.sport, self.dport, self.tx_seq, self.tx_ack, (TCP_HDR.size // 4) << 4, flags,
                          (TX_WIN >> 8) & 0xFFFF, 0, 0)
        self.dev.send_packet(PROTO_TCP, th + data)

    def sendable(self):
        sent = (self.tx_seq - self.rx_ack) & 0xFFFFFFFF
        return max(0, min(self.rx_win - sent, self.max_payload))

    def close(self, send_rst=True):
        if self.state == "dead":
            return
        if send_rst and self.state in ("connected", "connecting") and self.dev.alive:
            try:
                self.send_tcp(TH_RST)
            except Exception:
                pass
        self.state = "dead"
        self.established.set()
        with self.cond:
            self.cond.notify_all()
        if self.client:
            try:
                self.client.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                self.client.close()
            except Exception:
                pass
        self.dev.conns.pop((self.sport, self.dport), None)


class MuxDevice:
    def __init__(self, transport, device_id=1):
        self.t = transport
        self.id = device_id
        self.serial = transport.serial
        self.pid = transport.pid
        self.version = 0
        self.tx_seq = 0
        self.rx_seq = 0
        self.alive = True
        self.active = threading.Event()
        self.conns = {}
        self.next_sport = 1
        self._lock = threading.Lock()
        self._pkt = b""
        self.reader = threading.Thread(target=self._read_loop, daemon=True)

    # -- send
    def send_packet(self, proto, payload: bytes):
        with self._lock:
            if self.version >= 2:
                if proto == PROTO_SETUP:
                    self.tx_seq, self.rx_seq = 0, 0xFFFF
                total = MUX_V2.size + len(payload)
                hdr = MUX_V2.pack(proto, total, 0xFEEDFACE, self.tx_seq, self.rx_seq)
                self.tx_seq = (self.tx_seq + 1) & 0xFFFF
            else:
                total = MUX_V1.size + len(payload)
                hdr = MUX_V1.pack(proto, total)
            if total > USB_MTU:
                raise RuntimeError("packet larger than USB MTU")
            self.t.write(hdr + payload)

    def start(self, timeout=10):
        self.reader.start()
        log.info("sending mux version request")
        self.send_packet(PROTO_VERSION, struct.pack(">III", 2, 0, 0))
        if not self.active.wait(timeout):
            raise RuntimeError("iPhone did not answer the multiplexor handshake (is it unlocked?)")

    # -- receive
    def _read_loop(self):
        try:
            while self.alive:
                data = self.t.read()
                if data:
                    self._input(data)
        except Exception as e:
            log.warning("USB read stopped: %s", e)
        finally:
            self.alive = False
            for c in list(self.conns.values()):
                c.close(send_rst=False)

    def _input(self, data: bytes):
        # gather transfers split at USB_MRU, as usbmuxd does
        if self._pkt:
            self._pkt += data
            plen = struct.unpack(">I", self._pkt[4:8])[0]
            if len(data) == USB_MRU and len(self._pkt) < plen:
                return
            data, self._pkt = self._pkt, b""
        elif len(data) == USB_MRU and len(data) >= 8 and len(data) < struct.unpack(">I", data[4:8])[0]:
            self._pkt = data
            return
        if len(data) < 8:
            return
        proto, length = struct.unpack(">II", data[:8])
        if length != len(data):
            log.warning("size mismatch %d != %d", length, len(data))
            return
        hsize = MUX_V2.size if self.version >= 2 else MUX_V1.size
        if self.version >= 2:
            self.rx_seq = struct.unpack(">H", data[14:16])[0]
        body = data[hsize:]
        if proto == PROTO_VERSION:
            major = struct.unpack(">I", body[:4])[0]
            if major not in (1, 2):
                raise RuntimeError(f"unknown mux version {major}")
            self.version = major
            if major >= 2:
                self.send_packet(PROTO_SETUP, b"\x07")
            self.active.set()
        elif proto == PROTO_CONTROL:
            if body[:1] in (b"\x03", b"\x05"):
                log.warning("device says: %s", body[1:].decode(errors="replace"))
        elif proto == PROTO_TCP:
            self._tcp_input(body)

    def _tcp_input(self, body):
        sport, dport, seq, ack, _off, flags, win, _s, _u = TCP_HDR.unpack(body[:TCP_HDR.size])
        payload = body[TCP_HDR.size:]
        conn = self.conns.get((dport, sport))  # their dport is our sport
        if not conn:
            return
        conn.rx_seq, conn.rx_ack, conn.rx_win = seq, ack, win << 8
        if conn.state == "connecting":
            if flags != (TH_SYN | TH_ACK):
                log.info("port %d refused (flags 0x%02x)", conn.dport, flags)
                conn.state = "refused"
                conn.established.set()
                conn.close(send_rst=False)
                return
            with conn.slock:
                conn.tx_seq += 1
                conn.tx_ack += 1
                conn.send_tcp(TH_ACK)
            conn.state = "connected"
            log.info("port %d connected", conn.dport)
            conn.established.set()
        elif conn.state == "connected":
            if flags != TH_ACK:
                log.info("port %d closed by the iPhone (flags 0x%02x)", conn.dport, flags)
                conn.close(send_rst=False)
                return
            if payload:
                try:
                    conn.client.sendall(payload)
                except Exception:
                    conn.close()
                    return
                with conn.slock:
                    conn.tx_ack = (conn.tx_ack + len(payload)) & 0xFFFFFFFF
                    conn.send_tcp(TH_ACK)
            with conn.cond:
                conn.cond.notify_all()

    # -- connections
    def connect(self, dport, client_sock, timeout=10):
        with self._lock:
            while (self.next_sport, dport) in self.conns:
                self.next_sport += 1
            sport = self.next_sport
            self.next_sport = self.next_sport % 65535 + 1
        conn = MuxConn(self, sport, dport)
        conn.client = client_sock
        self.conns[(sport, dport)] = conn
        conn.send_tcp(TH_SYN)
        conn.established.wait(timeout)
        if conn.state != "connected":
            self.conns.pop((sport, dport), None)
            return None
        return conn

    def pump_client(self, conn):
        """Client socket -> device, respecting the device's window."""
        sock = conn.client
        try:
            while conn.state == "connected":
                with conn.cond:
                    while conn.state == "connected" and conn.sendable() <= 0:
                        conn.cond.wait(1)
                n = conn.sendable()
                if conn.state != "connected":
                    break
                data = sock.recv(n)
                if not data:
                    log.info("port %d closed by the computer", conn.dport)
                    break
                with conn.slock:
                    conn.send_tcp(TH_ACK, data)
                    conn.tx_seq = (conn.tx_seq + len(data)) & 0xFFFFFFFF
        except Exception:
            pass
        finally:
            conn.close()

    def stop(self):
        self.alive = False
        for c in list(self.conns.values()):
            c.close()
        self.t.close()


# ------------------------------------------------------------------ usbmuxd plist server

class MuxServer:
    def __init__(self, device: MuxDevice, pair_dir: Path, host="127.0.0.1", port=27116):
        self.dev = device
        self.pair_dir = Path(pair_dir)
        self.pair_dir.mkdir(parents=True, exist_ok=True)
        self.addr = (host, port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(self.addr)
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.buid = self._buid()
        self.thread = threading.Thread(target=self._accept_loop, daemon=True)

    def _buid(self):
        f = self.pair_dir / "SystemBUID.txt"
        if not f.exists():
            f.write_text(str(uuid.uuid4()).upper())
        return f.read_text().strip()

    def start(self):
        self.thread.start()
        return self

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass

    def _accept_loop(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._client, args=(c,), daemon=True).start()

    @staticmethod
    def _recv_exact(c, n):
        b = b""
        while len(b) < n:
            chunk = c.recv(n - len(b))
            if not chunk:
                raise EOFError
            b += chunk
        return b

    @staticmethod
    def _send(c, tag, obj):
        payload = plistlib.dumps(obj)
        c.sendall(struct.pack("<IIII", 16 + len(payload), 1, 8, tag) + payload)

    def _result(self, c, tag, n):
        self._send(c, tag, {"MessageType": "Result", "Number": n})

    def _device_entry(self):
        return {"MessageType": "Attached", "DeviceID": self.dev.id, "Properties": {
            "ConnectionSpeed": 480000000, "ConnectionType": "USB", "DeviceID": self.dev.id,
            "LocationID": 0, "ProductID": self.dev.pid, "SerialNumber": self.dev.serial}}

    def _client(self, c):
        try:
            while True:
                length, _ver, _msg, tag = struct.unpack("<IIII", self._recv_exact(c, 16))
                req = plistlib.loads(self._recv_exact(c, length - 16))
                mt = req.get("MessageType")
                log.info("client asks: %s %s", mt, {k: v for k, v in req.items()
                                                    if k in ("DeviceID", "PortNumber", "PairRecordID")})
                if mt == "ReadBUID":
                    self._send(c, tag, {"BUID": self.buid})
                elif mt == "ListDevices":
                    self._send(c, tag, {"DeviceList": [self._device_entry()] if self.dev.alive else []})
                elif mt == "Listen":
                    self._result(c, tag, RESULT_OK)
                    if self.dev.alive:
                        self._send(c, 0, self._device_entry())
                    while self.dev.alive:  # keep the listener open until the device goes
                        time.sleep(1)
                    self._send(c, 0, {"MessageType": "Detached", "DeviceID": self.dev.id})
                    return
                elif mt == "Connect":
                    port = socket.ntohs(int(req["PortNumber"]))
                    if int(req.get("DeviceID", 0)) != self.dev.id or not self.dev.alive:
                        self._result(c, tag, RESULT_BADDEV)
                        continue
                    conn = self.dev.connect(port, c)
                    if not conn:
                        self._result(c, tag, RESULT_CONNREFUSED)
                        continue
                    self._result(c, tag, RESULT_OK)
                    self.dev.pump_client(conn)  # socket is now a raw tunnel until it closes
                    return
                elif mt == "ReadPairRecord":
                    f = self.pair_dir / f"{req['PairRecordID']}.plist"
                    if f.exists():
                        self._send(c, tag, {"PairRecordData": f.read_bytes()})
                    else:
                        self._result(c, tag, RESULT_BADDEV)
                elif mt == "SavePairRecord":
                    (self.pair_dir / f"{req['PairRecordID']}.plist").write_bytes(req["PairRecordData"])
                    self._result(c, tag, RESULT_OK)
                elif mt == "DeletePairRecord":
                    (self.pair_dir / f"{req['PairRecordID']}.plist").unlink(missing_ok=True)
                    self._result(c, tag, RESULT_OK)
                else:
                    self._result(c, tag, RESULT_BADCOMMAND)
        except EOFError:
            pass
        except Exception:
            log.exception("client connection failed")
        finally:
            try:
                c.close()
            except Exception:
                pass
