# Application product MCP bridge

This stdio MCP server exposes one installed application's declared CLI tools.
The launcher accepts a package ID such as `weather` or `community-notices` and
the App's public product hostname. The bridge obtains that application's tool
catalog from its product endpoint.

Each Task chooses `apps[].interfaces`. Only applications selecting `cli` receive
product bridge registrations. GUI and CLI can be selected together for one App,
or separately for different Apps in the same world. Both interfaces use the
same installed instance and business state. They need not expose identical
operations: an App must implement and declare the interfaces it supports.

## Install and use

Install the launcher and server into the guest as root:

```bash
bash install.sh
```

The launcher is `/usr/local/bin/app-connector`. An ordinary guest user can
list a selected application's CLI operations:

```bash
app-connector weather --host weather.qingyu.cn --list-tools
```

Without `--list-tools`, the launcher starts the application's stdio MCP server.
The agent harness registers that server automatically. The operator terminal can
also send a product call directly, for example:

```bash
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_local_weather","arguments":{}}}' \
  | app-connector weather --host weather.qingyu.cn
```

Tool names and arguments come from the App's declared CLI interface. The bridge
preserves JSON Schema and refuses calls to undeclared tools.

## Runtime boundary

The Task compiler passes the selected App's public hostname to the launcher.
The launcher verifies the app and hostname against the root-owned CLI catalogue
before dropping privileges. It starts the fixed bridge with a minimal environment
and trusted working directory. Caller Node preloads, module paths and proxy
settings are discarded; a GUI-only app or a substituted hostname is rejected.

The gateway publishes `/mcp/<app_id>/tools` and `/mcp/<app_id>/call` only when that
App selects CLI. It publishes GUI routes only when the same App selects GUI.
An App selecting both receives both product interfaces; an unselected interface
returns 404. Controller and Engine administrative routes remain unavailable.

## Validation

`test/index.test.js` exercises MCP schema preservation, declared calls and an
ordinary terminal RPC for both an underscore-free ID and a hyphenated ID.
Harbor's `test_lifeworld_app_mcp_launcher.py` compiles the actual C launcher and
checks its accepted identifier grammar.
