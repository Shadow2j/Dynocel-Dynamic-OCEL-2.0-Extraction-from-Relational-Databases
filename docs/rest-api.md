# REST API

Run Dynocel as a service, so an application in any language can use it over HTTP. The application sends its
**activities** (what happened, when, by whom, to which objects), and Dynocel turns them into an OCEL 2.0 log
according to a YAML spec. A new application needs a new spec, not a change in Dynocel.

You need [Docker](https://docs.docker.com/get-docker/) with Compose. Run the commands from the root of this repository.

## 1. Start the example

```bash
docker compose up -d --wait api
```

The service is now on <http://localhost:8080>. Interactive documentation of every endpoint is on
<http://localhost:8080/docs>; click **Authorize** and enter `example-only-secret`.

The example is a help desk. Its spec, [`examples/tickets/tickets.yaml`](../examples/tickets/tickets.yaml), lists the
activities it accepts and the objects and events they become.

## 2. Send activities

[`examples/tickets/activities.json`](../examples/tickets/activities.json) holds four activities.

```bash
curl -X POST http://localhost:8080/api/v1/mappings/tickets/activities -H "X-API-Key: example-only-secret" -H "Content-Type: application/json" --data-binary "@examples/tickets/activities.json"
```

In Windows PowerShell, write `curl.exe` instead of `curl`.

```json
{"received":4,"stored":4,"duplicates":0}
```

## 3. Build the log

```bash
curl -X POST http://localhost:8080/api/v1/mappings/tickets/extract -H "X-API-Key: example-only-secret"
```

The answer is a summary: 4 events, 5 objects, and the number per type. Then look at one object, or download the log:

```bash
curl "http://localhost:8080/api/v1/mappings/tickets/trace?oid=ticket_1" -H "X-API-Key: example-only-secret"
curl -o tickets.json "http://localhost:8080/api/v1/mappings/tickets/log?format=json" -H "X-API-Key: example-only-secret"
```

The log opens in PM4Py and other tools that support OCEL 2.0. Stop the example with `docker compose down`.

## An activity

| Field | Required | Content |
|---|---|---|
| `type` | yes | one of the types under `source.activities` in the spec |
| `occurred_at` | yes | ISO 8601 with a time zone, for example `2026-03-02T08:00:00Z` |
| `data` | yes | the IDs of the objects involved, and other fields. The fields listed in the spec must be present; they may be `null` |
| `actor` | no | who did it |
| `id` | recommended | a unique ID from your application |

- **Send again after a network error.** An activity with an `id` that was already received is counted under
  `duplicates` and not stored twice. The same `id` with different content is refused with `409`.
- Without an `id`, two activities with exactly the same content count as one.
- A list of up to 1000 activities (5 MB) is stored completely or not at all.
- Send only what the analysis needs. Received activities are never deleted, so leave out names and other personal data.

### From JavaScript (Node.js 18 or newer)

```js
const res = await fetch('http://localhost:8080/api/v1/mappings/tickets/activities', {
  method: 'POST',
  headers: { 'X-API-Key': 'example-only-secret', 'Content-Type': 'application/json' },
  body: JSON.stringify({
    id: 'js-1',
    type: 'ticket.closed',
    occurred_at: new Date().toISOString(),
    actor: 'dewi',
    data: { ticket_id: 2, resolution: 'invoice corrected' },
  }),
});
if (!res.ok) throw new Error(await res.text());
console.log(await res.json());
```

### From PHP

```php
<?php
$body = json_encode([
    'id' => 'php-1',
    'type' => 'ticket.assigned',
    'occurred_at' => gmdate('Y-m-d\TH:i:s\Z'),
    'actor' => 'lead',
    'data' => ['ticket_id' => 2, 'agent_id' => 'dewi'],
]);
$ch = curl_init('http://localhost:8080/api/v1/mappings/tickets/activities');
curl_setopt_array($ch, [
    CURLOPT_POST => true,
    CURLOPT_POSTFIELDS => $body,
    CURLOPT_HTTPHEADER => ['X-API-Key: example-only-secret', 'Content-Type: application/json'],
    CURLOPT_RETURNTRANSFER => true,
]);
echo curl_exec($ch), PHP_EOL;
```

## Write the spec

```yaml
source:
  activities:
    ticket.created: [ticket_id, customer_id, subject]
```

Every activity type becomes a table that the rules read. Characters other than letters, digits and `_` become `_`:
`ticket.created` is read as `ticket_created`. Its columns are the fields of `data` plus `activity_id`, `occurred_at`
and `actor`. The rest of the spec works as described in [Write a spec](write-a-spec.md).

- Fields that are sent but not listed are stored too. `schema-check` reports them, so new data does not go unnoticed.
- To use a field that is not always sent, add it to `source.optional`: `ticket_created: [channel]`.
- A renamed field is refused with `422` and a message that names the missing field.
- `tenant` in a request is compared as a number when it consists of digits. Send `tenant_id` as a number too.

A spec with `source.database` or `source.databases` works through the API as well. There is nothing to send then:
`extract` reads the database.

## Endpoints

Paths that start with `/{m}` come after `/api/v1/mappings`. `{m}` is the `mapping` name in the spec.

| Endpoint | Purpose |
|---|---|
| `GET /api/v1/mappings` | the mappings this key may use |
| `POST /{m}/activities` | send one activity or a list |
| `POST /{m}/extract` | build the log. Optional body: `{"tenant": "1", "pull": true}` |
| `GET /{m}/summary?tenant=1` | summary of the last log |
| `GET /{m}/log?format=sqlite&tenant=1` | download the log, `sqlite` or `json` |
| `GET /{m}/trace?oid=ticket_1&tenant=1` | events of one object |
| `GET /{m}/schema-check` | compare the source with the baseline; the first call saves the baseline |
| `POST /{m}/schema-baseline` | save the current structure as the baseline |
| `GET /{m}/proposals`, `POST /{m}/proposals/detect` | list or look for mapping fixes |
| `POST /{m}/proposals/{id}/approve` | body: `{"reviewer": "alice"}` |
| `POST /{m}/proposals/{id}/reject` | body: `{"reviewer": "alice", "reason": "..."}` |

`GET /health` needs no key.

| Status | Meaning |
|---|---|
| `401` | missing or unknown `X-API-Key` |
| `404` | unknown mapping or object, a mapping this key may not use, or no log yet |
| `409` | the request conflicts with the current state; the message says why |
| `413` | more than 1000 activities or 5 MB in one request |
| `422` | the request or the data does not fit the spec |
| `502` | the source database cannot be reached |
| `504` | the operation took longer than `DYNOCEL_TIMEOUT` seconds (default 300) |

Errors have the form `{"detail": "..."}`.

## Run it for your own application

1. Make a folder with your specs. Every `*.yaml` file in it is one mapping.
2. Create a secret for each application, for example with `openssl rand -hex 32`.
3. From that folder:

   ```bash
   docker run -d --name dynocel --restart unless-stopped -p 127.0.0.1:8080:8080 -v "${PWD}:/work" -e "DYNOCEL_API_KEYS=shop:YOUR_SECRET:tickets" dynocel serve --host 0.0.0.0
   ```

   Build the image first with `docker compose build api`. For a spec that reads a database, add `--dotenv .env` at the end.

`DYNOCEL_API_KEYS` holds `name:secret:mappings` entries, separated by `;`. The mappings are separated by commas; `*`
means all of them. An application only sees the mappings of its own key.

- **A key gives full access to its mappings**, including every tenant and the approval of mapping changes. Keep it on
  your server, never in a browser or mobile app, and check your users' rights in your own application.
- Put a reverse proxy with HTTPS in front of the service when it is reachable from other machines.
- **Back up `output/`.** `activities.sqlite` holds the received activities and cannot be rebuilt.
- Run one container per state folder. Two containers on the same folder can overwrite each other's results.
- `extract` reads everything again and answers when it is done, so call it on a schedule or on demand, not after every
  activity.
