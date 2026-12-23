# The container healthcheck reads a heartbeat file

The image's healthcheck passes while `/tmp/alive` is under 60 seconds old. The bridge touches the file only while its web API answers.

- A container run with a read-only root filesystem needs a writable `/tmp` (compose: `tmpfs: /tmp`), or it never reads healthy.
- `python -m app.health.check` still works, for anyone whose own compose file calls it.
