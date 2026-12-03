# HaviLAB backend

A standalone Apache-2.0 Python REST backend for the HaviLAB browser app. See
[LICENSE](LICENSE), [NOTICE](NOTICE), and [REUSE.toml](REUSE.toml). This source
snapshot does not contain the browser app, model weights, datasets, or the
separately reviewed API specification files.

## Run locally

Install Python 3.11 or newer and [uv](https://docs.astral.sh/uv/).

Use a project folder with an `images/` subdirectory. Start with copies of your
images instead of the only originals. The backend saves annotations inside
`.hvat/` in the project folder. Before opening an existing project or upgrading,
make a separate backup of the project, including `.hvat/` if present, and verify
that you can restore it. Keep the backup current while you work.

```sh
uv run --locked --no-dev --no-group sam-cpu havilab-backend \
  --profile simple --data-dir /path/to/project
```

In the HaviLAB browser editor, connect to `http://127.0.0.1:3000`. The editor is
distributed separately from the backend; see [havilab.com](https://havilab.com/).
For the full profile without segmentation, use `--profile full --no-sam`.
For CPU SAM2, keep the `sam-cpu`
dependency group enabled and use the default full profile. Model weights are
downloaded on first use unless `--sam-offline` is set. Check the upstream
terms before redistributing models or native runtimes.

The server listens on loopback by default. It has no authentication and its
default CORS policy allows any origin. Do not expose it directly to the network.
Only allow an editor you trust to connect. For remote use, keep the server behind
an authenticated TLS reverse proxy with access and origin controls. Use one
server process per project directory.

## Build a Python distribution

```sh
uv build --no-sources
```
