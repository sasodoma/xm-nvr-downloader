# DVRIP protocol notes (Xiongmai "Sofia" firmware)

These notes come from building `xmdl.py` and from analysing the firmware of an
`NBD8008R-PL` NVR (firmware `V4.03.R11.7601…20191230`, main application `Sofia`, ARM).
Everything was verified against that device, unless marked *(unverified)*.

## Transport

TCP port 34567 (configurable on the device: *NetWork.NetCommon.TCPPort*). Each message
starts with a 20-byte little-endian header:

```
struct "<BB2xIIBBHI"
  u8   0xFF          magic
  u8   0             version
  u16  reserved
  u32  session id    (0 before login)
  u32  sequence number
  u8   total packets
  u8   current packet
  u16  message id
  u32  payload length
```

JSON payloads are UTF-8 followed by `\x0a\x00`, and the length includes those two bytes.
A reply uses the request's message id + 1. After login, put the session id in the header
and also in the JSON as `"SessionID": "0x0000000B"`.

## Messages used

| id | name | notes |
|---|---|---|
| 1000 | login | `{"EncryptType":"MD5","LoginType":"DVRIP-Web","PassWord":sofia_hash(pw),"UserName":u}`. The reply has `Ret`, `SessionID` (hex string) and `AliveInterval` (seconds). |
| 1006 | keepalive | `{"Name":"KeepAlive","SessionID":…}` every `AliveInterval` s. Replies (1007) arrive interleaved with other traffic. |
| 1020 | SystemInfo | model, firmware, channel counts (`DigChannel` for NVRs) |
| 1040 / 1042 | config set / get | e.g. `NetWork.NetCommon`, `NetWork.Nat`. To set: read the whole section, change one key, write it all back. |
| 1440 | OPFileQuery | file search, see below |
| 1424 | OPPlayBack *Claim* | precedes a download |
| 1420 | OPPlayBack *DownloadStart* / *DownloadStop* | |
| 1450 / 1452 | OPTimeSetting / OPTimeQuery | `"YYYY-MM-DD HH:MM:SS"` |
| 1550 | OPNetKeyboard | `{"Status":"KeyDown"/"KeyUp","Value":"Menu"}`: remote-control keys on the local GUI |

`sofia_hash`: MD5 of the password. Each pair of bytes is summed mod 62 and mapped to
`0-9A-Za-z`, giving 8 characters. The empty password gives `tlJwpbo6`.

Common `Ret` codes: 100 OK, 106/203 wrong username or password, 205 account locked,
119 no file found, 150/602/603 setting saved but only takes effect after a reboot (seen
when turning off `NetWork.Nat.NatEnable`).

## Searching recordings (1440)

```json
{"Name":"OPFileQuery","OPFileQuery":{"BeginTime":"2026-11-28 00:00:00","EndTime":"2026-11-28 23:59:59",
 "Channel":0,"DriverTypeMask":"0x0000FFFF","Event":"*","StreamType":"0x00000000","Type":"h264"}}
```

- `Channel` is 0-based.
- `Event`: `*` all, `R` regular, `M` motion, `A` alarm, `H` manual.
- At most 64 entries per reply. Page through by re-querying with `BeginTime` set to the last
  entry's `BeginTime`, and de-duplicate by `FileName`.
- Files that overlap the window are included.

Each entry has `BeginTime`, `EndTime`, `FileLength` (hex, in KiB) and `FileName`, e.g.
`/idea0/2026-11-28/001/12.00.00-12.15.00[R][@a1b][0].h264`. The letter in brackets is the
event type. On the test device, files are 15 minutes long.

## Downloading (1424 then 1420)

Both messages carry the same body, differing only in `Action`:

```json
{"Name":"OPPlayBack","OPPlayBack":{"Action":"Claim",
 "Parameter":{"PlayMode":"ByName","FileName":"/idea0/…h264","StreamType":0,"Value":0,"TransMode":"TCP"},
 "StartTime":"<file BeginTime>","EndTime":"<file EndTime>"}}
```

1. Send `Claim` (1424) and wait for its reply.
2. Send `DownloadStart` (1420) on the same connection.
3. The raw file bytes arrive as packets. A 1421 JSON acknowledgement may come first.
4. **A zero-length packet marks the end.**
5. Send `DownloadStop` (1420).

Narrowing `StartTime`/`EndTime` inside a file works, but is served about 2.5× slower.

One connection carries one download at a time. For parallelism, open several logged-in
connections; the device allowed about 10 in total (*NetWork.NetCommon.TCPMaxConn*).

## Recording container ("`.h264`")

The file is a sequence of frames, each starting with `00 00 01 Fx`:

| type | header | contents |
|---|---|---|
| `FC` | 16 B: codec (2 = H.264, 3 = H.265), fps, width/8, height/8, packed datetime, length | I-frame (Annex-B) |
| `FD` | 8 B: length | P-frame |
| `FA` | 8 B: codec (0x0E = G.711 A-law), rate, length (u16) | audio |
| `F9` | 8 B: type, ?, length (u16) | info |
| `FE` | like `FC` | JPEG |

Packed datetime: `sec | min<<6 | hour<<12 | day<<17 | month<<22 | (year-2000)<<26`.
Stripping the headers gives an elementary stream that ffmpeg can mux without re-encoding.
USB-stick exports use the same format.

## The download throttle (firmware analysis)

In `Sofia` (stripped ARM binary, function at `0x24d224` in this firmware version), the
download sender does this per packet:

1. It waits while more than 256 KB are queued for the client (`"onRecordDownloadPacket Wait
   Queue Timeout"`).
2. It sends one packet (32 KB with High Speed Download on, the `PackSize` from
   `ProductDefinition`, 20480, with it off).
3. It calls `usleep()` for

   ```
   (UseHSDownLoad ? 10 : 20) + 4 * (activePlaybacks + activeLocalPlayers)  milliseconds
   ```

   where `activeLocalPlayers` counts `CPlayer` instances decoding video for the NVR's own
   HDMI/VGA output (`CPlayer::getState`).

So each connection is capped at roughly `32 KB / delay`. A client can't change this. Only
High Speed Download (`NetWork.NetCommon.UseHSDownLoad`), fewer videos on the local monitor
and more parallel connections raise the total.

## Remote-control key names (1550)

`0`–`16`, `10Plus`, `Up`, `Down`, `Left`, `Right`, `Enter`, `Esc`, `Menu`, `Func`,
`Shift`, `PageUp`, `PageDown`, `Play`, `Pause`, `Stop`, `Fast`, `Slow`, `Next`, `Prev`,
`Back`, `Record`, `Search`, `Info`, `Alarm`, `Address`, `Backup`, `SPLIT`, `SPLIT1`,
`SPLIT4`, `SPLIT8`, `SPLIT9`, `SPLIT16`, `SPLIT25`, `SPLIT32`, `ShutDown`, `PTZ`, and PTZ
keys (`ZoomTele`, `ZoomWide`, `IrisSmall`, `IrisLarge`, `FocusNear`, `FocusFar`, …).
These were taken from the firmware's key table. `Menu` and `Esc` were verified.
