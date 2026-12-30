# Uniview NVR and cameras for Home Assistant

Control a Uniview (UNV) NVR and its cameras from Home Assistant, entirely on the local network, through the
devices' own **LAPI** (LightAPI) REST interface: no cloud, no Windows tools (EZStation / EZTools).

It is also an **NVR app**: live view and the NVR's recordings on a scrollable, zoomable time scale with seeking,
speed-up and motion markers, as a dashboard (see [The app](#the-app)). The cameras' own buttons (IR, reboot) still
come from Home Assistant's built-in ONVIF integration. This integration adds what ONVIF does not give:

* the **recorder's health**: disks (status, free space), the **clock** (a recorder with a wrong clock files its
  recordings under wrong times), and repair issues when either is wrong;
* **recording** per camera: off, continuous, or on motion (the NVR's record plan);
* **detection** per camera: arm and disarm motion, intrusion and tamper detection;
* **alarms pushed by the NVR**: motion and video loss per camera as sensors that go on *and off*, plus a
  `uniview_alarm` event for every alarm;
* each camera as a **camera entity** (main and sub stream, straight from the NVR), and the NVR's **recordings** on
  a time scale card and in the Media panel, played through Home Assistant;
* **every other LAPI call**, from automations and scripts (`uniview.request`, `uniview.call`).

Developed against an NVR302-08S (firmware B3226P72) with IPC324LR3 and IPC2124LR3 cameras. Other models should work
the same way where they speak LAPI; entities for something a camera lacks are simply not created.

## Set up

Add the integration (HACS: custom repository, category *Integration*), then *Add integration > Uniview*: the
address and login of the NVR (or of one camera). The same login is used for the cameras behind the NVR.

## Entities

| What | Entities |
| --- | --- |
| NVR | clock offset (s), per disk: status, free space, used %; buttons *Set time*, *Restart*; *Alarm push* (is the subscription alive) |
| Each camera (a device behind the NVR) | *Main stream* and *Sub stream* (camera entities), *Last event* (when it last saw motion; what the time scale card is bound to), *Online* (does the NVR reach it; Home Assistant's ONVIF connection cannot tell a hung camera), *Recording* (select: off / continuous / on motion / custom plan), *Motion*, *Video loss* (pushed alarms), switches *Motion detection*, *Intrusion detection*, *Tamper detection* |

*Custom plan* is a record plan set up elsewhere. Leaving it for another mode saves it, and *Custom plan* brings it
back; without a saved one the choice is refused. Switching *Motion detection* off keeps the plan it replaced.

Repair issues: the clock is more than 60 s from Home Assistant's; a disk is not normal.

Options: *Play recordings as 720p H.264* (the cameras record H.265, which not every browser plays; converting uses
a good part of one processor core while a recording plays).

## Alarms

The NVR does not stream events: it opens a connection to a subscriber for each one. The integration subscribes with
Home Assistant's own address and port (so **the NVR must be able to reach Home Assistant's HTTP port**), renews the
subscription every 20 minutes and takes it up again after the NVR restarts. Pushes are accepted only from the
configured device and only with the reference its subscription was given.

Every alarm fires `uniview_alarm`:

```yaml
trigger:
  - platform: event
    event_type: uniview_alarm
    event_data: {kind: motion, on: true, channel: 5}
```

with `type` (as the device says it, e.g. `MotionAlarmOn`), `kind` (`motion`, `video_loss`, `disk_offline`, ...), `on`
(`true` / `false`, `null` for a one-off event), `channel` (the camera, `null` for a disk or the system),
`source_type`, `source_id`, `timestamp`, `device`, `config_entry_id`. Motion on the NVR has an end event; the ONVIF
motion sensors of these cameras never turned off.

## The app

The **time scale card** is [a fork](https://github.com/jeanpijon/ha-surveillance-station) of
larsoss' [ha-surveillance-station](https://github.com/larsoss/ha-surveillance-station) card (MIT), bundled in
`frontend/` and loaded by the integration (`tools/sync_card.sh TAG` copies it in). Drag the bar to scroll through
time and let go to play from the white line, or tap a spot; +/- zoom the bar (5 minutes to a day); the speed
button cycles 1x, 2x, 4x, 8x; *Last event* / *Next event* jump to motion; *LIVE* goes back to the camera. Grey is
recording, blue is motion (the NVR marks the segments it cut for an event), the hatched part is the future.

```yaml
type: custom:surveillance-station-card
title: Recordings
cameras:                      # one card, a button per camera; switching keeps the moment you were watching
  - {entity: sensor.gate_last_event, live_entity: camera.gate_sub_stream, name: Gate}
  - {entity: sensor.garden_last_event, live_entity: camera.garden_sub_stream, name: Garden}
chunk: 60
first_chunk: 10               # the first piece after a jump is short, so it starts sooner
fetch_time: 8                 # the next piece is asked for early enough to keep up at 8x
ptz: false
```

[`docs/kamery.example.yaml`](https://github.com/jeanpijon/homeassistant-uniview/blob/main/docs/kamery.example.yaml)
shows a whole dashboard (live grid, recordings, settings) as used at home.

How it works: the card is bound to the camera's *Last event* sensor, whose attributes name the websocket command
(`uniview/timeline`: recordings and events between two times, from the NVR's own recording list) and the clip
address (`/api/uniview/play/<entry>/<channel>/<start>_<seconds>.mp4`). A clip is a complete MP4 (iOS needs Range
requests) that ffmpeg copies from the NVR's replay into a small cache in `/tmp` (12 files, 15 minutes). The NVR sends
a replay as fast as it can when the request says `Rate-Control: no`, about eight times real time (a minute in 7 s);
ffmpeg cannot add that header, so it talks to a small local forwarder (`rtsp_proxy.py`) that does, and that also ends
a replay once the NVR has gone quiet (the NVR never ends one itself). Eight times is also the fastest playback the
card offers, and the fastest the NVR can keep up with.

The forwarder also repairs the video. The NVR sends some small HEVC pictures as a fragment that is both the first and
the last of its picture, which ffmpeg rejects as illegal and drops ("Illegal combination of S and E bit"); every
picture that refers to a dropped one then fails to decode, up to the next keyframe (12 s on these cameras). The
forwarder rewrites such a packet as an ordinary one, and the clips decode without a single error.

**HEVC:** the cameras record H.265. Safari, iOS and the Companion app on current phones, and Chrome on a computer with
hardware HEVC decoding play it; otherwise turn on the option *Play recordings as 720p H.264*. That converts on the
CPU (a good part of a core, in real time only), so use a short `chunk` (20) with it and expect no speed-up.

## Recordings

*Media > Uniview recordings*: NVR, camera, month, day, recording. A recording is replayed by ffmpeg (Home Assistant's
own) from the NVR's RTSP replay into a fragmented MP4 while you watch; it plays in real time, and the stream ends by
itself (the NVR does not end a replay). The path is signed, and Home Assistant needs no extra port.

## Actions

`uniview.request` sends any request to the device, `uniview.call` calls an interface of Uniview's LAPI document by
name (`endpoints.py` has all 171, e.g. `get_channels_image_enhance`) and fills its channel. Both return the answer's
`Data`. `host` addresses another device with the same login, e.g. a camera behind the NVR (the NVR does not pass
every interface on: `Image/LampCtrl` and `Image/Illumination` it rejects).

```yaml
action: uniview.call
data: {name: get_channels_storage_schedule_record, channel: 5}
response_variable: plan
```

## unvctl

`tools/unvctl` looks at and changes a device from the command line (needs `httpx`; Home Assistant's Python has it):

```
unvctl info | time | channels | hdd | schedule [CH|all] | calendar CH YYYY-MM | records CH YYYY-MM-DD
unvctl ntp ADDRESS --apply            # the device's clock follows an NTP server
unvctl schedule-set all continuous --apply
unvctl get get_system_time_dst        # any interface of the document, by name or path
```

Read-only unless `--apply`; the record plans it replaces are saved to a backup directory first.

## Notes on the devices

* HTTP Digest, port 80. Answers are `{"Response": {"ResponseCode", "ResponseString", "Data"}}`; code 4 is "Not Supported".
* **HTTP 599 means "rejected"**: an interface the device does not have, or a value it does not accept (an NTP
  interval of 60 s: it is in seconds and an NVR takes only 5, 10, 15, 30 min, 1, 2, 3, 6, 12 h, 1 day, 1 week).
* An NVR numbers its cameras 1.., a camera itself is channel 0. Recording times are UTC epoch seconds.
* A record plan is a week plan: days 1..7 (Monday..Sunday) and 8 (holiday), each with time sections whose
  `ArmingType` is 0 for "always" (continuous) or 1 for "on motion". `RecordType` of a recording is a bit mask:
  4 motion, 128 scheduled, 512 line crossing, 1024 intrusion.
* The NVR pushes `{"Reference", "AlarmInfo": {"AlarmType": "MotionAlarmOn", "AlarmSrcType": 8, "AlarmSrcID": <channel>, "TimeStamp"}}`.
* New recordings overwrite the oldest when the disk is full; a full disk reports 0 GB free all the time.
* An NVR that is given an NTP server sets its cameras' clocks itself.
* The polling slows down to 15 minutes while the device does not answer, so a changed password cannot get the
  account locked by a retry every minute.

`endpoints.py` is generated from Uniview's "LightAPI InterFace" document by `tools/gen_endpoints.py`; the document
is not part of this repository.

## Development

```
docker run --rm -v $PWD:/w -w /w <image with pytest-homeassistant-custom-component, ha-ffmpeg and PyTurboJPEG> pytest -q
```

`tests/fake_lapi.py` is a fake device (Digest login, the LAPI envelope); `tests/fixtures/nvr.json` holds real
answers of an NVR302-08S, serial number removed.

## License

MIT.
