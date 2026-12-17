# CUA desktop MCP bridge

This stdio MCP server exposes ordinary keyboard, mouse, scrolling, cursor and
screenshot operations backed by the local CUA server. Coordinates are normalized
to `[0, 1000]`.

The tool set is intentionally limited to direct desktop interaction. Long-running
application work should be observed through the computer's normal applications;
shell `sleep` remains the ordinary way to pause before checking again.

Install it into a Linux desktop image as root:

```bash
bash install.sh
```

The default target is `/opt/cua-desktop`. `--list-tools` prints the exact runtime
tool list for image validation without connecting to the CUA server.
