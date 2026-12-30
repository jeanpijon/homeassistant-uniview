# Uniview NVR and cameras for Home Assistant

Control a Uniview (UNV) NVR and its cameras from Home Assistant, entirely on the local network, through the
devices' own **LAPI** (LightAPI) REST interface: no cloud, no Windows tools (EZStation / EZTools).

Live view and the cameras' own buttons come from Home Assistant's built-in ONVIF integration. This integration
adds what ONVIF does not give:

* the **recorder's health**: disks (status, free space), the **clock** (a recorder with a wrong clock files its
  recordings under wrong times), and repair issues when either is wrong;
* **recording** per camera: off, continuous, or on motion (the NVR's record plan);
* **detection** per camera: arm and disarm motion, intrusion and tamper detection;
* **alarms pushed by the NVR**: motion and video loss per camera as sensors that go on *and off*, plus a
  `uniview_alarm` event for every alarm;
* the NVR's **recordings in the Media panel**, played through Home Assistant (nothing is stored);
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
| Each camera (a device behind the NVR) | *Online* (does the NVR reach it; Home Assistant's ONVIF connection cannot tell a hung camera), *Recording* (select: off / continuous / on motion / custom plan), *Motion*, *Video loss* (pushed alarms), switches *Motion detection*, *Intrusion detection*, *Tamper detection* |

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
docker run --rm -v $PWD:/w -w /w <image with pytest-homeassistant-custom-component and ha-ffmpeg> pytest -q
```

`tests/fake_lapi.py` is a fake device (Digest login, the LAPI envelope); `tests/fixtures/nvr.json` holds real
answers of an NVR302-08S, serial number removed.

## License

MIT.
