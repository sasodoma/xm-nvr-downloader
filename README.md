# xm-nvr-downloader

> [!CAUTION]
> TRIGGER WARNING! This repo is almost completely vibe coded. If you don't
> like that, feel free to use the findings to implement things yourself.
>
> I'm just making the most of Claude before shareholders force it to
> start making money.

Download recordings from a **Xiongmai-based NVR/DVR** (the kind you use with the **XMEye**
app) straight over your local network: no cloud and no Chinese relay server. The device
can be fully cut off from the internet.

It talks the device's own "DVRIP"/NetSDK protocol on TCP port 34567, the same protocol the
XMEye app uses through the cloud. The NVR's proprietary `.h264` recordings are converted to
normal `.mp4` files without re-encoding.

- **Command line:** `xmdl.py`, Python 3 standard library only.
- **Desktop app:** `xmdl_gui.py` (PySide6), with a timeline per camera, drag-to-select,
  parallel downloads, progress and cancel.
- **Device tools:** sync the NVR clock to your PC (needed once NTP is blocked), toggle
  "High Speed Download", toggle the cloud relay, press remote-control keys.
- **Mock NVR** for development and testing without a device.

> Not affiliated with Xiongmai or XMEye. Use it only with devices you own or are allowed to
> access.

## Compatibility

Tested on an `NBD8008R-PL` NVR (HiSilicon Hi3536DV100) with firmware
`V4.03.R11.7601…20191230`. Many Xiongmai DVRs, NVRs and IP cameras speak the same
protocol (port 34567). Reports for other models are welcome.

## Quick start (command line)

Requires Python 3.9+, plus [ffmpeg](https://ffmpeg.org/) on PATH for MP4 conversion.

```powershell
$env:XM_HOST = "192.168.1.10"          # your NVR's IP
$env:XM_PASS = "your-nvr-password"     # or leave unset and you'll be prompted

python xmdl.py info                                         # model, firmware, clock, settings
python xmdl.py list     --from 2026-11-28 --to 2026-11-28   # recordings on one day, all cameras
python xmdl.py download --from "2026-11-28 18:00" --to "2026-11-28 19:00" --channels 1,2 --out D:\cctv
python xmdl.py convert  .\usb_export.h264                   # also converts USB-stick exports
```

(On Linux and macOS use `export XM_HOST=…`.) Output files are named like
`ch01_20261128_180000-181500_regular.mp4`. Files already present are skipped, so running the
same command again resumes the download.

Useful download options:

| Option | Effect |
|---|---|
| `--jobs N` | parallel connections (default 8; the NVR allows about 10 in total) |
| `--event M` | only motion recordings (`R` regular, `A` alarm, `H` manual, `*` all) |
| `--raw-only` / `--keep-raw` | keep the NVR's raw `.h264` instead of / in addition to the `.mp4` |
| `--no-audio` | drop the audio track |
| `--no-trim`, `--trim-below F` | when to fetch only part of a file (see below) |

Other commands: `bench`, `synctime`, `hsdownload on|off`, `cloud on|off`,
`key Menu|Esc|Up|…`. Run `python xmdl.py -h` for the details.

## Desktop app

```powershell
python -m pip install -r requirements.txt
python xmdl_gui.py
```

- **Connection:** host, port, user and password. *Test connection* shows the model, firmware
  and NVR clock. *Remember* stores the password in the OS keyring (Windows Credential
  Manager), never in a file.
- **Recordings:** choose a date/time range, cameras and event type. The timeline has one row
  per camera, coloured by event. Drag to select a range; click a bar to toggle one file.
- **Download:** parallel connections, overall progress, speed, time left and Cancel. MP4
  conversion is optional.
- **Device tools and Settings:** clock sync, High Speed Download, cloud relay, ffmpeg path,
  camera names.

Build a standalone Windows app (ffmpeg not bundled):

```powershell
python -m pip install pyinstaller
powershell -ExecutionPolicy Bypass -File build_gui.ps1        # dist\NVR Downloader\NVR Downloader.exe
```

## Why downloads are slow, and how to make them faster

The firmware deliberately paces downloads. After every 32 KB it sends, it sleeps:

```
(High Speed Download ? 10 : 20) ms + 4 ms × (active playbacks + videos shown on the NVR's own monitor)
```

With a 4-camera live view on the NVR's HDMI output, that's about **1 MB/s per connection**,
however fast your network is. What helps:

1. **Parallel connections.** This is the default (8); each connection gets its own pace.
2. **`xmdl.py hsdownload on`** halves the base delay.
3. **Leave the NVR's own screen on the playback page** (nothing playing) while downloading.
4. **Close XMEye**: its connections count toward the NVR's limit.

Measured on the test device (High Speed Download on):

| NVR's own screen | 1 connection | 8 connections |
|---|---|---|
| 4-camera live view | 1.04 MB/s | 7.8 MB/s |
| playback page, nothing playing | 1.56 MB/s | **9.6 MB/s** |

The NVR can also send part of a file (a time window), but about 2.5× slower. So the tools
only fetch part of a file when you want less than 35% of it; otherwise they download the
whole file. See [docs/PROTOCOL.md](docs/PROTOCOL.md) for the protocol and the details of the
firmware analysis.

## Cutting the NVR off from the internet

1. Block the NVR's internet access on your router (deny WAN for its IP).
2. `python xmdl.py cloud off` stops it trying to reach the cloud relay.
3. Run `python xmdl.py synctime` now and then. Its NTP can't reach the internet any more,
   so its clock drifts.

All of this tool's features keep working.

## Testing without an NVR

```powershell
ffmpeg -f lavfi -i testsrc=size=1280x720:rate=15 -f lavfi -i sine=frequency=440 -t 75 -c:v libx264 -g 30 -c:a aac any_clip.mp4
python make_sample.py any_clip.mp4 SAMPLE.h264        # wrap it in the NVR's frame format
python mock_nvr.py SAMPLE.h264 --port 34999           # fake NVR: 4 cameras, 2026-11-28 12:00-14:00
python xmdl.py --host 127.0.0.1 --port 34999 --password x list --from 2026-11-28 --to 2026-11-28
```

The mock accepts any password, paces downloads like the real NVR and enforces a connection
limit (`--max-conn`).

## Troubleshooting

- `-v` prints every protocol message (the login message's password field is a hash).
- `login failed: 106/203` means a wrong username or password. `205` means the account is
  locked after too many attempts; wait or reboot the NVR.
- "Connection refused" on port 34567: check the IP, and that the device's TCP port
  (*Network → TCP port*) is 34567.

## Credits

Protocol details were cross-checked against
[OpenIPC/python-dvr](https://github.com/OpenIPC/python-dvr) (MIT). The download throttle was
found by decompiling the NVR firmware with Ghidra.

## License

MIT. See [LICENSE](LICENSE).
