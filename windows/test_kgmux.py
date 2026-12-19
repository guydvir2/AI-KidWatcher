import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kgmux  # noqa: E402
from fake_device import FakeTransport  # noqa: E402


class MuxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dev = kgmux.MuxDevice(FakeTransport())
        self.dev.start(timeout=3)
        self.srv = kgmux.MuxServer(self.dev, Path(self.tmp.name), port=0).start()
        self.addr = f"127.0.0.1:{self.srv.port}"

    def tearDown(self):
        self.dev.stop(); self.srv.close(); self.tmp.cleanup()

    def test_handshake_v2(self):
        self.assertEqual(self.dev.version, 2)

    def test_pymobiledevice3_lists_and_tunnels(self):
        from pymobiledevice3 import usbmux

        async def run():
            devs = await usbmux.list_devices(usbmux_address=self.addr)
            self.assertEqual([(d.serial, d.connection_type) for d in devs], [("00008110-001A2B3C4D5E6F70", "USB")])
            mux = await usbmux.create_mux(usbmux_address=self.addr)
            self.assertTrue(await mux.get_buid())
            with self.assertRaises(Exception):
                await mux.get_pair_record(devs[0].serial)
            await mux.save_pair_record(devs[0].serial, devs[0].devid, b"<plist/>")
            await mux.close()
            sock = await devs[0].connect(62078, usbmux_address=self.addr)
            loop = asyncio.get_running_loop()
            blob = os.urandom(300_000).hex().lower().encode()[:400_000]  # bigger than the window
            await loop.sock_sendall(sock, blob)
            got = b""
            while len(got) < len(blob):
                got += await asyncio.wait_for(loop.sock_recv(sock, 65536), 10)
            sock.close()
            return got, blob

        got, blob = asyncio.run(run())
        self.assertEqual(got, blob.upper())
        self.assertTrue((Path(self.tmp.name) / "00008110-001A2B3C4D5E6F70.plist").exists())

    def test_refused_port(self):
        from pymobiledevice3 import usbmux

        async def run():
            d = (await usbmux.list_devices(usbmux_address=self.addr))[0]
            await d.connect(1234, usbmux_address=self.addr)
        with self.assertRaises(Exception):
            asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
