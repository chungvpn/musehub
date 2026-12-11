# Third-party notices

MuseHub's muse.ai transport layer is a rewritten adaptation of these MIT-licensed
projects (their transport, framing and route tables shaped this implementation):

## nikships/muse-cli
https://github.com/nikships/muse-cli
MIT License, Copyright (c) 2026 Nik Ships

## TriTue2011/muse2api
https://github.com/TriTue2011/muse2api
MIT License

## minhquan130599/MuseAI-API
https://github.com/minhquan130599/MuseAI-API
Unofficial Muse client reconstructed from an authorized browser capture.
Its `muse_ai/filesystem.py` and `muse_ai/attachments.py` document the
workspace upload contract (`POST /fs/write` with `data_base64`,
`overwrite`, `append`, `create_parent`) and the inline image item shape used
by `chat.stream`.

Their protocol documentation (`docs/PROTOCOL.md`) and source were read to
implement: HTTPS bootstrap (`/api/auth/check`, `/api/session`,
`/api/hatch/token`, `/api/hatch/vm/wake`), the Noise XX handshake against
`hatch.metaaivm.com`, protobuf envelope framing, `chat.history` /
`chat.stream` / `session.start` behaviour, and the rules for telling a genuine
assistant reply from a background push. The attachment work also follows
`event_resources` (sandbox paths, `delta.presentation`, `/media/raw/...`) and
the `fs.write` / workspace-upload contract described above.

No source file was copied verbatim; the protobuf descriptors are rebuilt in
`app/muse/proto.py` instead of shipping the upstream binary blobs.

MuseHub is an independent personal tool and is not affiliated with Meta or
muse.ai. Using it relies on a reverse-engineered, unversioned protocol, which
the service's terms may not permit.
