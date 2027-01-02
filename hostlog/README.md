# hostlog: why did this server lose its rental?

One file that runs on each GPU server, keeps a record of failures, and explains them afterwards.

```
scp hostlog/hostlog.py ubuntu@SERVER_IP:
ssh -t ubuntu@SERVER_IP sudo python3 hostlog.py install     # copies itself to /opt/hostlog and starts the recorder
```
On the server:
```
sudo hostlog report                            # last 24 hours
sudo hostlog report --hours 72
sudo hostlog report --at "2026-12-28 21:30"    # around one alert, in the server's local time
```
`sudo python3 hostlog.py report` also works without installing. It then uses only what the server's own logs still
have. Installing reads the last 14 days of those logs first, plus the kernel messages still in memory. Update by running the same two commands again.
Remove with `sudo hostlog uninstall`.

## What it records
| Source | What |
|---|---|
| Docker events | Each container's start and end, exit code, out-of-memory, and whether it was **stopped on request** or **stopped by itself** |
| Kernel log | Xid errors, GPUs falling off the bus, PCIe, IOMMU, disk, RAM and CPU errors, hangs |
| `kaalia.log`, `vastai` and `docker` services | Errors, without the lines healthy servers write all day |
| `Error_testresults.log` | A copy of Vast's own test errors, if that file appears |
| `/sys` | A GPU that stops answering (even when Vast still reports 8), loses its driver or drops PCIe lanes, and PCIe error counts |
| Itself | Reboots, and shutdowns that weren't clean |

"Stopped on request" covers the renter ending the rental and Vast ending it. Docker can't tell those apart.
The Docker exit code is the part that can't be recovered later: Docker forgets it once the container is removed.

## Safe on rented machines
- Changes nothing on the server apart from its own files in `/opt/hostlog` and `/var/log/hostlog`.
- Never opens a GPU and never runs `nvidia-smi`. The service is also blocked from GPU devices, and it doesn't read from a GPU that a VM has.
- No network access and no keys. Events stay on the server, readable by root only, 60 MB at most.
- Limited to 10% of one CPU core and 200 MB of RAM.
- Renter data: it doesn't read container output. Image names, commands, environment variables, keys, IPs and program names are
  stripped from the lines it keeps. That is pattern matching, so skim a report before posting it publicly.

## Tests
`python3 -m unittest discover tests`
