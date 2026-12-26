# Browser Runtime Pattern

- One shared browser runtime per host, started/stopped on demand.
- Remote debugging exposed locally only.
- One dedicated profile directory for the daemon.
- Multiple MCP clients may connect to the same browser via `--browserUrl`.
- Defensive cleanup ends browser DevTools MCP helper processes whose client is gone, never those of a live session.
- Safe teardown default: `ensure_browser.sh --stop` refuses to stop only if other MCP clients are detected; `--stop --force` is explicit override.