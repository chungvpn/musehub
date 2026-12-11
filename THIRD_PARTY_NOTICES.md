# Third-party notices

MuseHub's muse.ai transport layer is a rewritten adaptation of these MIT-licensed
projects (their transport, framing and route tables shaped this implementation):

## nikships/muse-cli
https://github.com/nikships/muse-cli
MIT License, Copyright (c) 2026 Nik Ships

## TriTue2011/muse2api
https://github.com/TriTue2011/muse2api
MIT License

Their protocol documentation (`docs/PROTOCOL.md`) and source were read to
implement: HTTPS bootstrap (`/api/auth/check`, `/api/session`,
`/api/hatch/token`, `/api/hatch/vm/wake`), the Noise XX handshake against
`hatch.metaaivm.com`, protobuf envelope framing, `chat.history` /
`chat.stream` / `session.start` behaviour, and the rules for telling a genuine
assistant reply from a background push.

No source file was copied verbatim; the protobuf descriptors are rebuilt in
`app/muse/proto.py` instead of shipping the upstream binary blobs.

MuseHub is an independent personal tool and is not affiliated with Meta or
muse.ai. Using it relies on a reverse-engineered, unversioned protocol, which
the service's terms may not permit.
