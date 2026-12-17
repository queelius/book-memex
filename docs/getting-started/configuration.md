# Configuration Guide

book-memex keeps a small set of user defaults (default library path, web server
host/port, CLI output preferences) in a single JSON file. Everything in it can be
overridden on the command line.

## Configuration file location

The file follows the XDG Base Directory specification:

```
$XDG_CONFIG_HOME/book-memex/config.json     # default: ~/.config/book-memex/config.json
```

`XDG_CONFIG_HOME` is used only when it is an absolute path. If that file does not
exist but a config from the project's `ebk` days does, the old file is read and
saved instead, so an existing setup keeps working and is never split across two
files. The legacy locations are checked in this order:
`$XDG_CONFIG_HOME/ebk/config.json`, `~/.config/ebk/config.json`,
`~/.ebk/config.json`. Nothing is moved.

## Configuration structure

The file has three sections. Defaults:

```json
{
  "server": {
    "host": "127.0.0.1",
    "port": 8000,
    "auto_open_browser": false,
    "page_size": 50
  },
  "cli": {
    "verbose": false,
    "color": true,
    "page_size": 50
  },
  "library": {
    "default_path": null
  }
}
```

- **server.host**: bind address for `book-memex serve`. Loopback by default
  because the REST API is unauthenticated (see [Web Server](../user-guide/server.md)).
- **server.port**: web server port.
- **server.auto_open_browser**: open a browser tab when the server starts.
- **server.page_size**: default number of books per page in the web UI.
- **cli.verbose**, **cli.color**, **cli.page_size**: CLI output defaults.
- **library.default_path**: the library used when a command's library argument
  is omitted (including `book-memex serve` and `book-memex mcp-serve`).

## Managing configuration

`book-memex config` is flag-based: every flag sets one value, and several flags
can be combined in one call.

```bash
# Show the current configuration
book-memex config --show

# Create the config file with defaults (if it does not exist)
book-memex config --init

# Set the default library
book-memex config --library-path ~/my-library

# Server defaults
book-memex config --server-host 127.0.0.1 --server-port 9000
book-memex config --server-auto-open        # or --no-server-auto-open

# CLI defaults
book-memex config --cli-verbose             # or --no-cli-verbose
book-memex config --no-cli-color            # or --cli-color

# Several at once
book-memex config --library-path ~/my-library --server-port 9000
```

There is no flag for the `page_size` values; edit the JSON file directly to
change them.

## Command-line overrides

Command-line options always take precedence over the configuration file:

```bash
book-memex serve ~/other-library --port 9000
book-memex --verbose import add book.pdf ~/my-library
```

## Common scenarios

### Work with one library

```bash
book-memex config --library-path ~/my-library
book-memex query list
book-memex serve
book-memex mcp-serve
```

### Network access to the web server

The server refuses to bind a non-loopback host unless you pass `--allow-remote`,
even if `server.host` is set to `0.0.0.0` in the config file:

```bash
book-memex serve ~/my-library --host 0.0.0.0 --allow-remote
```

Only do this on a trusted network: the REST API has no authentication and
includes destructive routes.

## Troubleshooting

### Configuration not picked up

```bash
book-memex config --show            # prints the values actually loaded
ls -la ~/.config/book-memex/config.json ~/.config/ebk/config.json
book-memex config --init            # create it if missing
```

### Invalid JSON

If the file cannot be parsed, or holds unknown keys, book-memex prints a warning
to stderr and falls back to the defaults (stdout stays clean, which matters for
`mcp-serve`). To start over, move the file aside (here the default location):

```bash
mv ~/.config/book-memex/config.json ~/.config/book-memex/config.json.bak
book-memex config --init
```

## Next steps

- [Quick Start Guide](quickstart.md)
- [Web Server and Reader](../user-guide/server.md)
- [MCP Server](../integrations/mcp.md)
- [CLI Reference](../user-guide/cli.md)
