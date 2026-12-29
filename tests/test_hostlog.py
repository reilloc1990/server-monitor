"""python3 -m unittest discover tests   (no root, no GPU and no network needed)"""
import importlib.util
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import unittest.mock

P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hostlog", "hostlog.py")
spec = importlib.util.spec_from_file_location("hostlog", P)
h = importlib.util.module_from_spec(spec)
spec.loader.exec_module(h)

G1, G2 = "0000:a1:00.0", "0000:e1:00.0"


def put(path, data="", mode="w"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, mode) as f:
        f.write(data)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.r = h.ROOT = self.tmp.name
        self.addCleanup(setattr, h, "ROOT", "")
        self.store = h.Store()
        for a in (G1, G2):
            d = f"{self.r}/sys/bus/pci/devices/{a}"
            put(d + "/vendor", "0x10de\n")
            put(d + "/class", "0x030000\n")
            put(d + "/current_link_width", "16\n")
            put(d + "/config", b"\xde\x10\x84\x26", "wb")
            self.bind(a, "nvidia")

    def bind(self, a, drv):
        ln = f"{self.r}/sys/bus/pci/devices/{a}/driver"
        if os.path.lexists(ln):
            os.unlink(ln)
        if drv:
            os.makedirs(f"{self.r}/drivers/{drv}", exist_ok=True)
            os.symlink(f"{self.r}/drivers/{drv}", ln)

    def codes(self):
        return [e["code"] for e in self.store.mem]


class Classify(unittest.TestCase):
    def test_lines(self):
        for src, text, want in [
            ("kernel", "NVRM: Xid (PCI:0000:e1:00): 79, pid='<unknown>', name=<unknown>, GPU has fallen off the bus.", "GPU_LOST"),
            ("kernel", "NVRM: Xid (PCI:0000:01:00): 31, pid=812, name=blender, Ch 00000008, MMU Fault", "XID_APP"),
            ("kernel", "NVRM: Xid (PCI:0000:01:00): 119, pid=812, name=x, Timeout waiting for RPC from GSP!", "XID"),
            ("kernel", "vfio-pci 0000:a1:00.0: not ready 65535ms after FLR; giving up", "VFIO_RESET"),
            ("kernel", "NVRM: Attempting to remove device 0000:a1:00.0 with non-zero usage count!", "GPU_BUSY"),
            ("kernel", "AMD-Vi: Event logged [IO_PAGE_FAULT device=a1:00.0 domain=0x0a address=0x0]", "IOMMU_FAULT"),
            ("kernel", "pcieport 0000:e0:01.1: AER: Corrected error message received from 0000:e1:00.0", "PCIE_CORR"),
            ("kernel", "pcieport 0000:e0:01.1: AER: Uncorrected (Fatal) error received: 0000:e1:00.0", "PCIE_FATAL"),
            ("vast", "vfio 0000:a1:00.0: failed to open group 40", "VFIO_ERROR"),
            ("vast", "Error: GPU error, unable to start instance.", "START_FAIL"),
            ("vast", "failed to inject CDI devices: unresolvable CDI devices nvidia.com/gpu=3", "CDI"),
        ]:
            self.assertEqual((h.classify(src, text) or [None])[0], want, text)
        for text in ("usb 1-1: new high-speed USB device", "docker0: port 1(veth) entered disabled state",
                     "Kernel command line: quiet rcupdate.rcu_cpu_stall_cputime=1",
                     "secret.py invoked oom-killer: gfp_mask=0xcc0", "python3[812]: segfault at 0 error 4 in libc.so.6"):
            self.assertIsNone(h.classify("kernel", text), text)
        # Real lines from a healthy TC192-00008
        for src, text in [
            ("vast", "[2026-12-29 02:38:34.042] [Kaalia] [warning] P3328479  failed to open infile  /var/lib/vastai_kaalia/data/protected_instances/C.59941844"),
            ("vast", "[2026-12-29 02:30:17.692] [KaaliaX] [debug] P3328479 Read completed or error: Success"),
            ("vast", 'failed to open cdi override file: "/var/lib/vastai_kaalia/cdi_overrides/0230"'),
            ("docker", 'time="2026-12-28T20:57:04Z" level=error msg="Handler for GET /v1.43/containers/2519/json returned error: write unix /run/docker.sock->@: write: broken pipe"')]:
            self.assertIsNone(h.classify(src, text), text)

    def test_renter_data_removed(self):
        for text, secret in [
            ("Error: Command 'docker run -e HF=abc --name C.1 me/private:1 bash' returned non-zero exit status 125", "private"),
            ("failed {'id': 5, 'image': 'me/private', 'env': {'A': 'hunter2'}}", "hunter2"),
            ("failed {'id': 5, 'image': 'me/private'}", "private"),
            ('failed to create task: runc create failed: exec: "/srv/mybot": stat /srv/mybot: no such file or directory', "mybot"),
            ("error HF_TOKEN=hf_abcd1234", "hf_abcd"),
            ("error api_key: sk-12345", "sk-12345"),
            ("error connecting 203.0.113.9:4000", "203.0.113.9"),
            ("cannot add ssh-ed25519 AAAAC3Nz/abc bob@example.com", "AAAAC3"),
            ("error for bob@example.com", "bob"),
            ("NVRM: Xid (PCI:0000:01:00): 31, pid=812, name=my_model.py, Ch 8", "my_model"),
            ("Out of memory: Killed process 812 (secretproj) total-vm:1kB", "secretproj"),
            ("error fetching https://u:p@host/x", "u:p"),
        ]:
            self.assertNotIn(secret, h.clean(text))
        kept = h.clean("Error: Command 'docker run x' returned non-zero exit status 125")
        self.assertIn("exit status 125", kept)
        self.assertIn("0000:a1:00.0", h.clean("vfio 0000:a1:00.0: group 40 is not viable"))


class Gpu(Base):
    def test_vm_cycle_then_stuck(self):
        w = h.Watcher(self.store, {})
        w.bindings(0, 0)
        self.bind(G1, "vfio-pci")
        w.bindings(10, 1)
        w.bindings(5000, 1)
        self.assertEqual(self.codes(), ["OTHER"])  # long VM rental is not "stuck"
        w.bindings(5010, 0)
        w.bindings(5700, 0)
        w.bindings(9000, 0)
        self.assertEqual(self.codes(), ["OTHER", "GPU_STUCK"])
        self.assertIn(G1, self.store.mem[-1]["text"])

    def test_off_the_bus(self):
        w = h.Watcher(self.store, {})
        w.health(0)
        put(f"{self.r}/sys/bus/pci/devices/{G2}/config", b"\xff" * 4, "wb")
        for t in (60, 120, 180):
            w.health(t)
        self.assertEqual(self.codes(), ["GPU_LOST"])

    def test_never_reads_a_gpu_in_a_vm(self):
        self.bind(G1, "vfio-pci")
        d = f"{self.r}/sys/bus/pci/devices/{G1}"
        for f in ("config", "current_link_width"):
            os.unlink(f"{d}/{f}")
            os.mkfifo(f"{d}/{f}")  # opening either would hang the test
        h.Watcher(self.store, {}).health(0)

    def test_link_gone_and_aer(self):
        d = f"{self.r}/sys/bus/pci/devices/{G1}"
        put(d + "/aer_dev_fatal", "TOTAL_ERR_FATAL 0\n")
        w = h.Watcher(self.store, {})
        w.health(0)
        w.bindings(0, 0)
        put(d + "/current_link_width", "8\n")
        put(d + "/aer_dev_fatal", "TOTAL_ERR_FATAL 2\n")
        w.health(60)
        os.rename(f"{self.r}/sys/bus/pci/devices/{G2}", f"{self.r}/gone")
        w.bindings(70, 0)
        self.assertEqual(sorted(self.codes()), ["GPU_GONE", "LINK", "PCIE_FATAL"])


class Logs(Base):
    def test_kaalia_tail_and_rotation(self):
        p, off = self.r + h.KAALIA, {}
        put(p, "[2026-12-28 20:00:00] hello\n[2026-12-28 20:00:01] Error: GPU error, unable to start inst")
        h.tail_kaalia(self.store, off)
        self.assertEqual(self.codes(), [])
        put(p, "ance.\nlast failed line\n", "a")
        os.rename(p, p + ".1")
        put(p, "2026-12-28 20:05:00 new error\n")
        h.tail_kaalia(self.store, off)
        h.tail_kaalia(self.store, off)
        self.assertEqual([e["text"][-11:] for e in self.store.mem], ["t instance.", "failed line", "0 new error"])

    def test_repeats_are_capped(self):
        for i in range(500):
            self.store.line("kernel", f"pcieport 0000:e0:01.1: AER: Corrected error {i}", 1000 + i)
        self.store.line("kernel", "pcieport 0000:e0:01.1: AER: Corrected error 9", 2000)
        self.assertEqual(len(self.store.mem), 7)
        self.assertIn("495 more", self.store.mem[5]["text"])

    def test_journal(self):
        us = h.journal_line(json.dumps({"__REALTIME_TIMESTAMP": "1798488661000000", "_TRANSPORT": "kernel",
                                        "MESSAGE": list(b"NVRM: GPU at PCI:0000:e1:00: GPU has fallen off the bus.")}), self.store)
        self.assertEqual((us, self.codes()), (1798488661000000, ["GPU_LOST"]))
        self.assertIsNone(h.journal_line("garbage", self.store))


class Docker(Base):
    CID = "97d1e928b3f9448cc00471f62774cd019a263d95f91243d290d209f58c827648"

    def ev(self, act, ts, **attr):
        return json.dumps({"Type": "container", "Action": act, "timeNano": int(ts * 1e9),
                           "Actor": {"ID": self.CID, "Attributes": {"name": "C.68657054", "image": "me/private:1", **attr}}}).encode() + b"\n"

    def test_stopped_or_died(self):
        k = {}
        for e in (self.ev("start", 10), self.ev("kill", 3700, signal="15"), self.ev("kill", 3700.1, signal="9"),
                  self.ev("die", 3701, exitCode="137", execDuration="3691"),
                  self.ev("start", 4000), self.ev("die", 4100, exitCode="1"), b"junk"):
            h.docker_event(e, self.store, k)
        self.assertEqual(self.codes(), ["OTHER", "ENDED", "OTHER", "SELF_EXIT"])
        self.assertIn("C.68657054 (97d1e928b3f9) was stopped on request after 1h 1m, exit 137", self.store.mem[1]["text"])
        self.assertNotIn("private", json.dumps(self.store.mem))

    def test_socket_stream(self):
        """A stand-in Docker API on a real unix socket, chunked like the real one."""
        os.makedirs(self.r + "/var/run")
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(self.r + h.DOCKER_SOCK)
        srv.listen(1)
        self.addCleanup(srv.close)

        def serve():
            c, _ = srv.accept()
            self.req = c.recv(4096).decode()
            c.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
            for b in (self.ev("start", 10), self.ev("die", 20, exitCode="139")):
                c.sendall(b"%x\r\n%s\r\n" % (len(b), b))
            c.sendall(b"0\r\n\r\n")
            c.close()
        t = threading.Thread(target=serve)
        t.start()
        self.assertEqual(h.docker_scan(self.store, 5, {}), 20 * 10**9)
        t.join()
        self.assertTrue(self.req.startswith("GET /events?"))
        self.assertIn("segfault", self.store.mem[-1]["text"])

    def test_dockerd_log(self):
        t = 'time="2026-12-29T02:34:16.858773059Z" level=info msg="Container failed to exit within 0s of signal 15 - using the force" container=' + self.CID
        self.store.line("docker", t, 1)
        self.store.line("docker", f'time="2026-12-29T01:33:19Z" level=error msg="Error setting up exec command in container C.68657054: container {self.CID} is not running"', 2)
        self.assertEqual([e["text"] for e in self.store.mem], ["container 97d1e928b3f9 was told to stop, then killed",
                         'error: Error setting up exec command in container C.68657054: container 97d1e928b3f9 is not running"'])


class Report(Base):
    def test_first_report_from_tc192_00008(self):
        """What its first report got wrong: routine sudo lines, unnamed containers, missing Xid 31."""
        sudo = "vastai_kaalia : PWD=/var/lib/vastai_kaalia ; USER=root ; COMMAND=/usr/bin/timeout -k 75 60 nvidia-smi -pm 1"
        self.assertIsNone(h.classify("vast", sudo))
        self.assertTrue(h.NOISE_RE.search(h.clean(sudo)))  # as stored by the first version
        cid = "3c9e01afe106bce17634668d322046bfc9f90444c7e6d204093b9f9d8f5de706"
        L = self.store.line
        L("kernel", "NVRM: Xid (PCI:0000:81:00): 31, pid=151311, name=blender, intr 00000000. MMU Fault: ENGINE GRAPHICS", 100)
        L("docker", f'level=error msg="Error setting up exec command in container C.68619437: container {cid} is not running"', 200)
        for i in range(3):
            L("docker", f'level=info msg="ignoring event" container={i:064x} module=libcontainerd topic=/tasks/delete', 300 + i)
        L("docker", f'level=info msg="Container failed to exit within 0s of signal 15 - using the force" container={cid}', 400)
        r = h.build_report(self.store.mem, 0, 500, True, 150)
        self.assertIn("Xid 31 (GPU memory page fault)", r)
        self.assertIn("C.68619437 (3c9e01afe106) was told to stop", r)
        self.assertIn("unnamed container exited", r)
        self.assertIn("  x3, last", r)
        self.assertIn("only went back to", r)

    def test_history_import_merges(self):
        old = h.DATA, h.EVENTS, h.STATE
        h.DATA, h.EVENTS, h.STATE = self.r, self.r + "/events.jsonl", self.r + "/state.json"
        self.addCleanup(lambda: [setattr(h, k, v) for k, v in zip(("DATA", "EVENTS", "STATE"), old)])
        now = time.time()
        live = h.Store(h.EVENTS)
        live.add("vast", "vastai_kaalia : PWD=<removed> ; USER=<removed> ; COMMAND=<removed> -k 75 60 nvidia-smi -pm 1", ts=now)
        live.add("docker", "C.1 (aaaaaaaaaaaa) stopped by itself, exit 1", "SELF_EXIT", "warn", now)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - 100))
        put(self.r + h.KAALIA, f"[{stamp}.1] [Kaalia] Error: GPU error, unable to start instance.\n")
        put(self.r + h.SELFTEST, "GPU 3 copy test bad\n")
        with unittest.mock.patch.object(h, "journal_scan", return_value=(0, 0)), unittest.mock.patch.object(h, "dmesg_scan"):
            for _ in range(2):  # reinstalling must not duplicate
                st = {}
                h.import_history(st)
        self.assertEqual(sorted(e["code"] for e in h.read_events(0)), ["SELFTEST", "SELF_EXIT", "START_FAIL"])
        h.tail_kaalia(live, st["offsets"])
        self.assertEqual(len(h.read_events(0)), 3)  # nothing read twice after the import

    def test_failed_start_shows_what_came_before(self):
        t = time.time()
        self.store.line("kernel", "vfio-pci 0000:a1:00.0: not ready 65535ms after FLR; giving up", t - 200)
        self.store.line("vast", "Error: GPU error, unable to start instance.", t - 100)
        self.bind(G1, None)
        r = h.build_report(self.store.mem, t - 3600, t, True)
        self.assertLess(r.index("did not come back from a reset"), r.index("A rental failed to start"))
        self.assertIn("not ready 65535ms", r.split("RENTAL ENDS AND FAILED STARTS")[1].split("SERVER NOW")[0])
        self.assertIn("NOT usable", r)


if __name__ == "__main__":
    unittest.main()
