# Troubleshooting

| Message | Cause and fix |
|---|---|
| `cannot connect to the database: ... Connection refused` | The server is not running, or the URL says `localhost` inside a container, where it means the container itself. Use `host.docker.internal` for a database on your computer |
| `cannot connect to the database: ... password authentication failed` | Wrong user or password. Special characters in a password must be URL-encoded: `@` becomes `%40`, `#` becomes `%23` |
| `database URL is not set: APP_DB_URL` | The variable named in the spec is missing. Pass `--dotenv .env`, or set it in the environment |
| `No such file or directory: '/work/app.yaml'` | The container only sees the folder mounted at `/work`. Run the command from the folder with the spec |
| `Permission denied` when writing to `output` (Linux) | The container runs as user 1000. With Compose, set `DYNOCEL_UID` to the result of `id -u`. With `docker run`, add `--user "$(id -u)"` |
| `Rules cannot run on the source schema` | A table or column that a rule reads is missing. Run `dynocel check`, then `dynocel review propose` |
| Every table is reported as dropped or missing | The database account has no `SELECT` right on the tables, so PostgreSQL hides them. Also check `source.schema` |
| `non-reference objects without events` | An object is not part of any event. Add it to an event's `e2o`, narrow the object query, or set `reference: true` for master data |
| `time/attributes differ between rows with the same eid` | One event ID covers different events. Make `eid` more specific |
| `events without an E2O relation` | The object column of an event is NULL. Usually a JOIN did not match; check the join columns |
| `No schema baseline yet` | Run `dynocel check --save` first |
| A proposal fails the check `no reference: the old spec fails` | No baseline was saved before the schema changed, so the fix cannot be verified. Correct the spec by hand, then run `check --save` |
| `DYNOCEL_API_KEYS is not set` or `entry 1 must look like ...` | `serve` needs at least one key: `name:secret:mappings`, with a secret of at least 16 characters and no `:` or `;` in it |
| `serve` works in the container but not from your computer | Start it with `--host 0.0.0.0` and publish the port with `-p` |
| `the source has no events to export` | No activities were received yet, or the tenant has no data |
| `export needs pm4py` | Installed without the extra. Run `pip install ".[export]"` |
| `serve needs FastAPI` | Run `pip install ".[server]"` |
| Changes in the source code have no effect in Docker | Rebuild the image: `docker compose build` |

Exit codes: `0` success, `1` `check` found a breaking change, `2` wrong input or no connection, `3` the rules do not
match the schema. `review` returns `0` also when it prints an error in its JSON output, so scripts must check the
`error` key.
