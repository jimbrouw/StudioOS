# Select camera recordings

The dashboard's **Browse & download camera recordings** section has separate
Browse and Download selected buttons for each enabled camera. Nothing is
selected automatically. Browse reads the card catalog; it does not copy media.
Tick individual masters, proxies, or sidecars, review the count, total GB and
destination, then confirm Download selected. Video playback is not included.

Sizes are decimal GB (1 GB = 1,000,000,000 bytes), including the selection total
and copy progress. Small sidecars retain up to six decimal places. Dates are
camera-reported local timestamps unless a UTC timestamp is supplied by the SDK.

## Coverage and identity

Only the requested, configured camera MAC is used. For these new operations,
direct-IP connection additionally requires that the observed ARP entry matches
the configured MAC/IP; otherwise the helper uses SDK discovery and matches the
returned camera MAC. A missing or mismatched identity fails closed.

The helper checks exact idle recording state in Remote mode before connecting
in Sony Contents Transfer mode. The bridge serializes the complete session,
including release and restoration of only the target's previously warm link,
against recording, transfer, card probes, format and camera deletion requests.
Status refreshes read cached browser state and do not query the cameras.

Both SDK catalogs are queried without newest-file, resolution or extension
filters: slot-aware RemoteTransfer and Contents Transfer date folders. Their
coverage differs; entries identify the API. The same physical recording may
appear in both API views. Matching names alone are not proof that two entries
are the same source, so they are not silently merged. Review type, size, date,
folder and API when selecting. Unsupported/inaccessible API calls appear in
the catalog's coverage details. This is **not a complete card image**. Contents
Transfer does not provide card slot, full filesystem path or a source checksum.
Ambiguous source identities fail closed instead of choosing an arbitrary file.

## Local files and resume

Downloads go to the configured camera `ingestFolder`, under:

```text
CAMERA N/Selected recordings/<stable source ID>/<original filename>
CAMERA N/Selected recordings/manifest.json
```

This isolates duplicate names from different slots, folders, timestamps or SDK
views. Existing conflicting files are never overwritten. The manifest records
the entire approved selection before transfer, each source identity and size,
destination, pending/transferring/verified/failed status, error and local SHA-256.

Each transfer re-enumerates the source after reconnect and resolves its stable
identity; transient SDK handles are not trusted across sessions. The SDK writes
into a fresh `.partial-*` directory. Only a successful SDK completion callback
and exact size match permit finalization. An atomic hard link publishes the
file without replacing an existing path. The per-file receipt is then persisted.
Cleanup warnings do not invalidate an already verified final file.

To resume, browse again and select the same files. Only matching source records
with verified local size and checksum are skipped; incomplete files are retried
in a fresh temporary directory. Interrupted partial data is preserved and is
not treated as a finished recording. A failed session stops at the first error;
later approved files remain pending. No files are deleted from the card, sent
to LucidLink, or emailed by this feature. Local checksum verification is not a
claim of source checksum equality.

Free space must cover the remaining selected bytes plus a 5% margin, with a
minimum 1 GiB margin. Selection lists expire after 30 minutes and must then be
refreshed. Successful downloads do not enter the existing newest-file delivery
or cleanup flow automatically.

## API

`POST /record/recordings/inventory` with `{"cameraId":"fx30-b"}` starts an
asynchronous read-only catalog job. `GET /record/status` exposes
`state.browser_running` and `state.recording_browser[cameraId]`, including the
catalog ID, entries, limits, errors, destination and progress.

`POST /record/recordings/download` requires `cameraId`, `catalogId`, a nonempty
`selectedIds` array from that same catalog, and
`"confirmation":"DOWNLOAD SELECTED"`. It copies exactly those sources.

## Tests and candidate build

From the repository root:

```sh
PYTHONPATH=fx30_bridge /usr/bin/python3 -m unittest discover -s fx30_bridge/tests -v
bash fx30_bridge/sony_rec_src/build.sh
```

The build writes `fx30_bridge/sony-rec.new`; it does not replace `sony-rec`.
SDK-boundary mocks (no SDK Init or real camera connection):

```sh
clang++ -std=c++17 -I fx30_bridge/sony_rec_src \
  fx30_bridge/sony_rec_src/test_recording_browser.cpp \
  -L fx30_bridge -lCr_Core -Wl,-rpath,"$PWD/fx30_bridge" \
  -o /tmp/studioos-recording-browser-test
/tmp/studioos-recording-browser-test
```

The deployment-config test is skipped in checkouts without the deliberately
untracked `config.json`; it runs on the studio Mac. Mocks cover idle/unknown
states, SDK enumeration and detail failures, sidecars, wrong camera identity,
busy gates, insufficient space, duplicate names, callback correlation,
interruption, resume checksums, conflicting paths, size verification, pending
manifest entries, cleanup warnings and target-only warm restoration.

## Studio deployment and rollback

The active studio source is
`/Users/podcaststudio/Developer/StudioOS-Build-V4/fx30_bridge`, not the similarly
named workspace source. Recheck the process listening on 3030, its working
directory and actual command/config before changing it. Preserve local changes.

1. Save the running commit, `bridge.py`, live `sony-rec`, config location and
   checksums into a timestamped local `service-activation-backups` directory.
   Keep credentials local; do not commit machine configuration or build output.
2. Fetch the approved source revision, run the Python tests on that Mac, build
   `sony-rec.new`, and run the SDK mocks before replacing a live executable.
3. Recheck recording, recording action, ingest and browser state. Stop only the
   identified bridge process/service while idle, and verify its warm helper
   processes have ended. Preserve the previous launch method and config.
4. Install the candidate atomically, restart the bridge with the original config
   and background-service mode, then verify `/health`, port/PID/source path,
   enabled warm links and the deployed source/binary hashes.
5. Open the dashboard and browse each camera sequentially. Verify the list and
   warm-link restoration before approving any media download.

Rollback while idle: stop that bridge, restore the saved `bridge.py` and
`sony-rec`, and restart with the saved command/config. The new module can remain
on disk unused. Verify the original health and warm links. Do not reset Git,
overwrite configuration, clear manifests, or remove media as part of rollback.
