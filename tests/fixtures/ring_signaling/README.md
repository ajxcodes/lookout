# Ring signaling fixtures

Every file in this directory is **synthetic**. Values are invented shapes taken
from `docs/reverse-engineering/ring-protocol-notes.md` §4.3; no on-device capture
body, account identifier, token, SDP, or ICE candidate from a real session is
copied here.

- `client/<type>.json` — one client→server message per §4.3 type.
- `server/<type>.json` — one server→client message per §4.3 type.
- `variants/*.camel.json` — the §4.4 camelCase spelling of a server fixture.

`server/push_event.json` also carries the §6 event-plane CV mapping fields
(`eventType`, `startTime`, `cv`) and stays synthetic and URL-free.

Each file is shaped `{"synthetic": true, "notes": "...", "message": {...}}`.
Identifiers (`doorbot_id`, `session_id`, `dialog_id`) are fixed synthetic values;
SDP bodies are loopback-only fakes and ICE candidates use `127.0.0.1`.

The capture record at `docs/reverse-engineering/ring-signaling-capture-results.md`
remains `PENDING` until an operator's throwaway-account capture confirms envelope
casing, live `entry_point` values, and the `session_created` → `stream_info`
sequence. The fixtures deliberately tolerate both casings; they do not choose
one.

`live_view` uses `SYNTHETIC_ENTRY_POINT` because static analysis recovered no
live-view entry-point literal. Do not replace it with a guess.
