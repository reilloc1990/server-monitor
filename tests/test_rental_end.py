"""Rental-ended alerts must only blame errors that appeared during that rental."""
import os
import sys
import unittest
from unittest import mock

for k in [k for k in os.environ if k.startswith("VAST_KEY_") or k.endswith("_WEBHOOK_URL") or k == "HYDRA_API_KEY"]:
    del os.environ[k]  # never reach the real platforms or channels
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import monitor  # noqa: E402

ERR = "Error: GPU error, unable to start instance."


class RentalEnd(unittest.TestCase):
    def run_polls(self, polls, state=None):
        """polls: (minute, gpus rented, vm error). Returns the alerts sent."""
        state = state or {"machines": {}, "fetch_errors": {}, "last_heartbeat": 0}
        sent = []
        with mock.patch.object(monitor, "market_check"), mock.patch.object(monitor, "refresh_pauses"), \
                mock.patch.object(monitor, "checkin_due", return_value=False), \
                mock.patch.object(monitor, "send_alert", sent.append), mock.patch.object(monitor, "log"), \
                mock.patch.object(monitor.advisor, "request"), mock.patch.object(monitor.time, "time") as now:
            for minute, rented, err in polls:
                now.return_value = 1_800_000_000 + minute * 60
                m = {"id": 1, "hostname": "TC192-00099", "num_gpus": 8, "gpu_name": "RTX 4090", "verification": "verified",
                     "timeout": 0, "listed": True, "vm_error_msg": err, "current_rentals_running": int(rented > 0),
                     "gpu_occupancy": " ".join(["D"] * rented + ["x"] * (8 - rented))}
                with mock.patch.object(monitor, "collect", return_value=({"vast:4090:1": monitor.vast_status(m)}, [])):
                    monitor.poll(state)
        return [a for a in sent if "** rental ended" in a or "** RENTAL ENDED" in a]

    def test_error_from_before_the_rental(self):
        a = self.run_polls([(0, 0, None), (1, 0, ERR), (20, 8, ERR), (80, 0, ERR), (84, 0, ERR)])
        self.assertEqual(len(a), 1)
        self.assertIn("cause unknown", a[0])
        self.assertIn("from before this rental: VM error: " + ERR, a[0])

    def test_error_during_the_rental(self):
        a = self.run_polls([(0, 0, None), (20, 8, None), (50, 8, ERR), (80, 0, ERR), (84, 0, ERR)])
        self.assertIn("RENTAL ENDED with errors", a[0])

    def test_error_right_after_the_rental(self):
        a = self.run_polls([(0, 0, None), (20, 8, None), (80, 0, None), (82, 0, ERR), (84, 0, ERR)])
        self.assertIn("RENTAL ENDED with errors", a[0])

    def test_no_error(self):
        a = self.run_polls([(0, 0, None), (20, 8, None), (80, 0, None), (84, 0, None)])
        self.assertIn("no errors reported", a[0])

    def test_state_from_the_previous_version(self):
        old = {"machines": {"vast:4090:1": {"online": True, "verified": True, "offline_polls": 0, "alerted_offline": False,
               "label": "TC192-00099", "gpus": 8, "vm_error": ERR, "vm_error_seen_rented": True, "rented": True,
               "rented_since": 1_799_990_000, "gpus_rented_prev": 8, "listed": True}}, "fetch_errors": {}}
        a = self.run_polls([(0, 8, ERR), (5, 0, ERR), (9, 0, ERR)], old)
        self.assertIn("cause unknown", a[0])


if __name__ == "__main__":
    unittest.main()
