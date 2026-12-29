# Uniview NVR and cameras for Home Assistant

Control a Uniview (UNV) NVR and its cameras from Home Assistant, entirely on the local network, through the
devices' own **LAPI** (LightAPI) REST interface: no cloud, no Windows tools (EZStation / EZTools).

Live view, motion events and the cameras' own buttons come from Home Assistant's built-in ONVIF integration;
this integration adds what ONVIF does not give: the recorder's disks and clock, record schedules, detection
arming, recordings in the Media panel and the device's event push.

**Status: work in progress.** What exists so far:

* `custom_components/uniview/lapi.py`: the async LAPI client (no Home Assistant imports). Digest authentication,
  one request at a time, retries, typed helpers and `call(name, ...)` for any
  of the 171 interfaces in `endpoints.py`.
* `tools/unvctl`: look at and change a device from the command line (read-only unless `--apply`).

## unvctl

```
unvctl info | time | channels | hdd | schedule [CH|all] | calendar CH YYYY-MM | records CH YYYY-MM-DD
unvctl ntp ADDRESS --apply            # the device's clock follows an NTP server
unvctl schedule-set all continuous --apply
unvctl get get_system_time_dst        # any interface of the document, by name or path
```

See the header of `tools/unvctl` (needs `httpx`; Home Assistant's own Python has it).

## Notes on the devices (NVR302-08S, firmware B3226P72; IPC324LR3 / IPC2124LR3 cameras)

* HTTP Digest, port 80. Answers are `{"Response": {"ResponseCode", "ResponseString", "Data"}}`; code 4 is "Not Supported".
* An NVR numbers its cameras 1.., a camera itself is channel 0. Recording times are UTC epoch seconds.
* The NVR passes some per-camera interfaces through (`Image/Enhance`, `Image/Advanced/Exposure`, detection plans)
  and answers HTTP 599 ("rejected") for others (`Image/LampCtrl`, `Image/Illumination`): ask the camera for those.
* HTTP 599 is also the answer to an invalid value, e.g. an NTP interval the device does not offer: it is in
  seconds and an NVR takes only 5, 10, 15, 30 min, 1, 2, 3, 6, 12 h, 1 day, 1 week.
* A record plan is a week plan: days 1..7 (Monday..Sunday) and 8 (holiday), each with time sections whose
  `ArmingType` is 0 for "always" (continuous recording) or 1 for "on motion" (event recording).
* Recording lists come as `RecordInfos` of `{Begin, End, RecordType}`; `RecordURL` gives the RTSP replay URL.

`endpoints.py` is generated from Uniview's "LightAPI InterFace" document by `tools/gen_endpoints.py`.

## License

MIT.
