# Hosting in production

The platform runs today under a demo profile with development fallbacks for every secret. This
document is what has to change, in the order it has to change, and the gaps that are still open.

Companion documents: [configuring the platform](configure.md),
[monitoring and error checking](monitoring-and-errors.md), and
[security scanning](security-scanning.md) — which carries the findings of the last scan and the
reasoning behind what was not changed.

## What has to change

**Set both profile switches or neither.** They decide the same things — whether a missing secret is
fatal, and whether payload encryption is enforced — but they are separate settings on separate
services, so setting one leaves the platform half in production.

| Setting | Developer | Production | What it changes |
| --- | --- | --- | --- |
| `SPRING_PROFILES_ACTIVE` | `demo` | `prod` | backend-java: secrets become mandatory, payload encryption enforced |
| `ENVIRONMENT` | `demo` | `production` | backend-python: the same, for that service |
| `AUTH_JWT_SECRET` | empty | 48 random bytes, base64 | Empty falls back to a key published in this repository |
| `CRYPTO_MASTER_KEY` | empty | 32 random bytes, base64 | The same, for stored secrets |
| `PAYLOAD_PRIVATE_KEY` | empty | RSA-2048 PEM, newlines as `\n` | The same, for portal payloads |
| `PAYLOAD_ENCRYPTION_ENFORCED` | `false` | `true` (implied by the profile) | Unencrypted `/api` calls refused |
| `DB_HOST` | `host.docker.internal` | your database host | |
| `SMTP_HOST` | often empty | your mail host | Empty means sign-in codes are never sent |
| `APISIX_*_ADMIN_KEY` | `change-me-...` | generated | Admin access to the gateways |
| `USAGE_INGEST_TOKEN` | `change-me-...` | generated | Lets anything post fabricated usage data |
| `PUBLIC_SANDBOX_URL` | the local name | your sandbox URL | Shown to partners as the base URL to call |
| `TRY_IT_MODE` | `GATEWAY` | `GATEWAY` | `SIMULATE` answers from documentation instead of really calling |
| `KEYCLOAK_ADMIN_PASSWORD` | `admin` | generated, or drop the service | Nothing connects to Keycloak today |
| `VALKEY_PASSWORD` | empty (a development value) | `openssl rand -base64 24` | Read by both the valkey container and backend-python. If they disagree the gateway answers 500 on every rate-limited route |
| `NGINX_HSTS` | empty | `max-age=31536000; includeSubDomains` | Empty means no HSTS header. Empty is correct locally — see below |
| `DOCS_ENABLED` | unset | unset | Unset follows the profile, which switches the API reference off in production |

**`NGINX_HSTS` is empty on purpose outside production.** The local certificate is self-signed and
the four names are under a domain nobody running the stack owns, so a browser told to pin them to
https keeps doing it for the full `max-age` after the containers are gone, with no way to serve
plaintext again and clear it. It is the one setting here whose wrong value follows someone home.

It must always be *declared*, even as an empty value, because nginx renders it with `envsubst`: an
undefined variable is left in the rendered file literally and served as the header's value, which
looks configured and does nothing. `check_security_headers` fails on exactly that.

Under the production profile a missing `AUTH_JWT_SECRET`, `CRYPTO_MASTER_KEY` or
`PAYLOAD_PRIVATE_KEY` **stops the service starting**. That is deliberate: the alternative is running
on a keypair committed to a public repository, and a platform that will not start is a better
failure than one that appears to work.

## Hardware and shape

1,000 requests a minute is about 17 a second, which is small for APISIX. The sizing below is driven
by resilience and by the regulator's expectations, not by that throughput.

| Tier | Per node | Nodes | Note |
| --- | --- | --- | --- |
| APISIX gateways | 2 vCPU, 4 GB | 2 per environment | Sandbox and production stay **separate deployments**, so a sandbox credential can never reach production |
| etcd | 2 vCPU, 4 GB | 3 | Gateway configuration. Three for quorum, not for load |
| Control planes | 2 vCPU, 4 GB | 2 each | Both services, behind the same nginx |
| nginx | 2 vCPU, 4 GB | 2 | TLS termination and the route map |
| Valkey | 2 vCPU, 4 GB | 2 | Rate-limit counters, shared across gateway nodes |
| PostgreSQL | 4 vCPU, 16 GB | 1 + standby | Managed service preferred; it holds everything |

Two availability zones in the primary region, and a DR region if CSCRF requires it. The data
constraint is residency — India — and a MeitY-empanelled provider, rather than capacity.

**What to watch as load grows**: rate-limit counters are in Valkey, so that is the first shared
bottleneck; usage events are written in batches from the gateways and accumulate in PostgreSQL,
where the retention is 30 days; and the control planes are stateless, so they scale horizontally
without coordination.

The compose file in `infra/` is a **developer and demo arrangement**, not a production deployment.
It runs one of everything on one host, publishes the backends on the loopback interface for the test
harness, and includes a Keycloak that nothing uses. For production, take the
images and the environment contract from it and deploy them with whatever you run elsewhere.

## TLS, DNS and the network

Four names, and they stay four: nginx serves a different site per name and closes the connection on
anything it does not recognise. A partner's traffic and an administrator's never share an origin.

| Name | Serves | Reachable from |
| --- | --- | --- |
| `admin.apigw.com` | Management portal and the admin API | Your corporate network only |
| `developer.apigw.com` | Developer Portal | Partners, over the internet |
| `sandbox-api.apigw.com` | Sandbox gateway | Partners |
| `api.apigw.com` | Production gateway | Partners |

**The cipher suites are already narrowed.** nginx offers TLS 1.2 and 1.3 only, and on 1.2 six ECDHE
AEAD suites and nothing else — no CBC, so LUCKY13 does not apply, and no static-RSA suite, so every
session has forward secrecy. Server preference is on and session tickets are off, because nginx
generates a ticket key at start-up and never rotates it, which would undo that forward secrecy.
Verify after deploying with the real certificate:

```bash
docker run --rm drwetter/testssl.sh --quiet -p -s -U api.apigw.com:443
```

**Replace the certificate.** `infra/nginx/make-certs.sh` produces a self-signed CA for local work.
Production takes a certificate from your usual authority, covering all four names, installed at
`infra/docker/certs/server.crt` and `server.key` or wherever your deployment mounts them.

**The management portal should not be on the public internet.** Nothing in the platform enforces
that — it is a network decision, and the one with the largest effect on this platform's exposure.

What must be reachable outbound, from the control planes:

- The database.
- The APISIX admin APIs, on both gateway deployments.
- SMTP, or an HTTPS mail provider. Note that **outbound SMTP is blocked on the current network**
  while 443 is open, which is why an HTTPS provider is the safer assumption.
- The partner backends the gateways forward to.

What must not be reachable, and in the compose arrangement is now published on `127.0.0.1` only:

| Not reachable | Why |
| --- | --- |
| The control plane's own port (8090) | Bypasses nginx, and with it the route map and every response header |
| Valkey (6379) | A Redis-compatible store **with no password**. Published on all interfaces this was readable and writable by anything on the network, which is a well-worn route to code execution. Production needs `requirepass` as well as a private network |
| The gateways' Admin API (9180) | Creates routes on the data plane, guarded only by an admin key whose default is `change-me-…` |
| Keycloak (8180) | Admin password defaults to `admin`, and nothing connects to it |
| The core-banking stand-ins (8091/8092) | Moved to their own project on 2026-10-28, so they no longer ship with the platform at all. They should never run in production |

Only nginx belongs on a public interface. The compose file binds everything else to loopback — check
it the same way on a real deployment, because a published port is easy to reintroduce:

```bash
docker compose ps --format '{{.Service}} {{.Ports}}' | grep 0.0.0.0
```

## What is hardened, and what the hardening does not cover

A VAPT engagement will ask about each of these, so here is what is set and why.

**Response headers**, on all four hostnames, from `infra/nginx/snippets/`:

| Header | Value | What it buys |
| --- | --- | --- |
| `Content-Security-Policy` | per site — see below | The one that matters |
| `Strict-Transport-Security` | from `NGINX_HSTS`; empty locally | No downgrade to http |
| `X-Content-Type-Options` | `nosniff` | An uploaded OpenAPI file is not guessed to be HTML |
| `X-Frame-Options` | `DENY` | Clickjacking; `frame-ancestors` repeats it for modern browsers |
| `Referrer-Policy` | `strict-origin-when-cross-origin` | A partner id in a URL does not leave in a referer |
| `Cross-Origin-Opener-Policy` | `same-origin` | No cross-origin window handle on these documents |
| `Permissions-Policy` | camera, microphone, geolocation and the rest denied | An injected script cannot reach hardware either |
| `X-Permitted-Cross-Domain-Policies` | `none` | Legacy Flash/Acrobat policy files |

There are **three** content security policies, because one policy strict enough for the portals
would not load the API reference, and relaxing the whole site for one page is how a CSP becomes
decoration:

- **The portals** get `script-src 'self'` with no `'unsafe-inline'` and no `'unsafe-eval'`. This is
  the directive that turns a stored-XSS finding into a non-event, and the Vite builds satisfy it:
  one same-origin module script, no inline script in `index.html`, and nothing in either bundle
  calls `eval` or `new Function`.
- **The API reference** at `/swagger-ui.html` gets its own, scoped to that location: FastAPI's page
  is an inline bootstrap script and the bundle comes from jsdelivr. It is not served in production
  at all.
- **The two gateway names** get `default-src 'none'`, since they serve partner API traffic and
  never a document.

Two concessions in the portal policy, both deliberate and worth being able to explain:

- **`'unsafe-inline'` in `style-src`.** The React components set about 370 inline `style`
  attributes, and CSP cannot tell those from an injected one. Styles are not script, so the
  residual risk is restyling rather than execution. Removing it means moving those into the
  stylesheet.
- **`fonts.googleapis.com` and `fonts.gstatic.com`.** `packages/ui/src/styles.css` `@import`s IBM
  Plex from Google Fonts — a third-party request from an administrative portal. Self-hosting the
  two font files would remove both the exception and the request.

**No framework banner.** uvicorn runs with `--no-server-header`, so nothing answers with
`Server: uvicorn`. nginx hides an upstream's `Server` header anyway, so this only showed through on
the control plane's own port — which is exactly where a scanner reaches it.

**The API reference is off in production.** `DOCS_ENABLED` unset means `/swagger-ui.html`, `/redoc`
and `/v3/api-docs` are absent from the route table under the production profile — 404, not a guarded
page. Set it to `true` for a deployment that keeps the port internal and wants the reference.

**Dependencies are pinned and hashed.** `backend-python/requirements.lock` holds all 34 packages the
image installs, each with a sha256, and the Dockerfile installs with `--require-hashes`. Two builds
a month apart now produce the same image, and the SBOM in `sbom/` describes what is actually
running. Regenerate with `backend-python/tools/relock.sh` after editing `pyproject.toml`.

**The images are built from a current base, not a published tag.** nginx and both gateways are built
from their upstream image with its OS packages brought to the distribution's patch level, because
the published tags lag it — `nginx:1.29-alpine` freshly pulled still shipped a curl that Alpine had
fixed. curl itself is removed from every image that does not need it, which it never did: it was the
largest single source of unfixed critical advisories in the Python image and in both nginx images.
`backend-python` sits on Debian 13. The numbers, and what each change was worth, are in
[security scanning](security-scanning.md).

**No compression on `/api/`.** A compressed response whose length varies with attacker-chosen input
is the BREACH precondition, and these bodies carry key reveals and IPV salts. It costs nothing here:
under the production profile they are encrypted envelopes, and ciphertext does not compress. Static
assets are still compressed.

What this does **not** cover, and nobody should imply otherwise in a report: query strings are still
unencrypted (deliberate — see the gaps below), there is no metrics endpoint or log shipping, and
nothing scans the SBOM against a vulnerability feed on a schedule.

## The cutover

The order is forced by what depends on what.

1. **Database first.** Create the role, database and schema with `infra/postgres/local-setup.sql`.
   Confirm you can connect as `apigw` from where the control planes will run.
2. **Secrets.** Generate the three, put them in whatever holds secrets for you, and confirm **both**
   services will receive identical values.
3. **etcd, then the gateways.** APISIX will not start without etcd. Two deployments, sandbox and
   production, with different admin keys.
4. **backend-python.** It applies the migrations, so the schema exists only after this has started
   once. Watch for the migration lines in its log, then check `/actuator/health`. If you run more
   than one instance, start them together without ceremony: each migration takes a PostgreSQL
   advisory lock, so the second waits rather than racing.
5. **Confirm the payload keypair took.** Every portal call fails if the service is holding a
   different key from the one the portal encrypts to:

    ```bash
    curl -s http://<python>:8090/api/crypto/public-key | grep -o '"kid":"[^"]*"'
    ```

    Across several instances this must return the same `kid` from each. They derive it from
    `PAYLOAD_PRIVATE_KEY`, so a difference means one of them did not receive the value.

6. **nginx**, with the real certificate, the four names resolving, and `NGINX_HSTS` set. Confirm the
   response headers before anything else is pointed at it:

    ```bash
    curl -sI https://admin.apigw.com/ | grep -iE 'strict-transport|content-security|x-frame'
    ```

7. **Verify** with `infra/sanity.sh`, pointed at the real host. 22 checks, read-only. Then
   `backend-python/tests/check_security_headers.py` for the headers, the banner and the docs.
8. **The first two administrators**, by insert, then everything else through the portal.
9. **One end-to-end test with a real partner** before any traffic: onboard an API, publish it
   through the approval, register an organization, issue a sandbox key, and have them call it.

Rolling back is undramatic for the services — they hold no state, so redeploy the previous image.
**Flyway migrations do not roll back.** `V8` renamed a role and `V9` added a NOT NULL column;
reverting the code without reverting the schema leaves the old code reading a column it does not
know, which is survivable, while reverting the schema under new code is not. Take a database
snapshot before a release that carries a migration.

## Backup, restore and rotation

One database holds everything: APIs, partners, key hashes, products, mappings, the audit trail and
the error log. The services hold no state. So the backup policy is the database's, plus the secrets.

**Back up**: PostgreSQL, at whatever RPO the regulator expects, and the three secrets, wherever you
keep secrets. A database restored without its `CRYPTO_MASTER_KEY` has unreadable IPV salts, and one
restored without `AUTH_JWT_SECRET` simply signs everyone out — the first is data loss, the second is
an inconvenience.

**Test the restore.** A backup of this database is only useful if the key that decrypts its secrets
is restorable with it.

What each rotation actually costs:

| Secret | To rotate | Effect |
| --- | --- | --- |
| `AUTH_JWT_SECRET` | New value on both services, restart both | Everyone is signed out once. No data effect |
| `PAYLOAD_PRIVATE_KEY` | New keypair on both, restart both | Open portal pages fail once and recover on reload — they are told the key id has changed |
| `CRYPTO_MASTER_KEY` | **Decrypt and re-encrypt the stored values first** | Not a restart. Skip the re-encryption and every partner's IPV salt is unreadable, permanently |
| `USAGE_INGEST_TOKEN` | New value on the control planes and both gateways | Usage stops being recorded until all four agree |
| `VALKEY_PASSWORD` | New value on Valkey and both control planes, restart, **then re-publish every route** | A published route carries the password it was written with. Changing the password does not touch existing routes, and the rate limiter is only reached on an authenticated call — so nothing fails until a real partner request, which then gets a 500. `backend-python/tools/resync_gateway.py` is what re-publishes them |
| APISIX admin keys | New value on the gateways and both control planes | Publishing an API fails until they agree |

Partner security keys are a different matter and rotate themselves: issuing a new one keeps the
previous valid for a 20-minute overlap, so an integration can cut over without downtime. Only a hash
is ever stored, so a key cannot be recovered — only replaced.

## Open gaps

These are known and unresolved. None is hidden in the code; all of them are cheaper to decide now
than to discover later.

- [x] ~~The approval can be bypassed on the Java port~~ — closed. `backend-java` no longer starts
      with the stack, so there is no second port to reach. It sits on its own compose profile and is
      brought up only to run the parity gates: `docker compose --profile app --profile java up -d`.
- [x] ~~All three scheduled jobs are Java's~~ — ported. Key expiry, sign-in code cleanup and
      error-log retention run in `backend-python`, each tick taking an advisory lock so two
      instances cannot double-run them. Java never had that guard.
- [x] ~~Flyway lives in backend-java~~ — ported. `backend-python` applies the same files from
      `backend-python/migrations/` against the same ledger.
- [ ] **Mail.** Outbound SMTP is blocked on the current network. Decide between an HTTPS mail
      provider and a network change — without one, nobody can sign in, because a production
      deployment will not return the code in the response.
- [ ] **Two administrators minimum**, or nothing can ever be published.
- [x] ~~Two endpoints are unported~~ — ported. The Swagger/Postman importer and Try it live both
      run in `backend-python`, each proven against Java by feeding both the same input and
      comparing. The demo seeder moved too.
- [ ] **Query strings are not encrypted.** A deliberate decision: payload encryption covers bodies
      and responses. Nothing sensitive travels in a query string today — dates, a status, a partner
      id, a search term — but a VAPT tester will ask, and the answer is "by design, and here is what
      is in them".
- [x] ~~No security response headers, and a framework banner~~ — closed. CSP, HSTS, COOP,
      Permissions-Policy and the rest are served on all four hostnames; uvicorn no longer names
      itself. `check_security_headers` is the gate, and it fails on an unsubstituted `NGINX_HSTS`
      as well as on a missing one.
- [x] ~~The API reference is served in every profile~~ — closed. Absent from the route table under
      the production profile; `DOCS_ENABLED=true` puts it back deliberately.
- [x] ~~Dependencies resolve at build time~~ — closed. `requirements.lock`, installed with
      `--require-hashes`.
- [ ] **No metrics endpoint, no log shipping.** Monitoring is the database and the health probes.
- [ ] **Keycloak runs and nothing connects to it.** Either drop the service or give it a purpose; an
      unused identity provider with a default password is a finding waiting to happen.
- [x] ~~Vulnerability scanning is not scheduled~~ — partly closed. `sbom/scan.sh` runs Grype over
      every SBOM and **exits non-zero on a *fixable* High or Critical**, which is the line worth
      failing a build on; a base image's tail of advisories with no fixed version does not make the
      gate permanently red. It is not yet wired into CI, and that is the remaining step. Cadence,
      results and the reasoning behind what was left alone: [security scanning](security-scanning.md).
- [x] ~~`backend-java` carries four critical advisories~~ — patched. `tomcat.version` pinned to
      11.0.25, Guava and Jackson 2 pinned in `dependencyManagement`; 64 of 64 Java tests pass.
      Whether the service should exist at all is still open, but it is no longer a security
      question — only whether 95 cross-check assertions are worth a second service.
- [ ] **etcd is nine criticals behind** in the Go standard library and `golang.org/x/net`, fixable
      only by a newer image — and v3.5.33 is the last of the 3.5 line, so this means etcd 3.6 and a
      datastore migration. It publishes no port and is reachable only from the gateways.
- [ ] **The gateways still carry 3 critical / 81 high** with no fixed version at this APISIX patch
      level. Clearing them means a newer APISIX on a newer base.
- [x] ~~Valkey has no password~~ — closed. `VALKEY_PASSWORD` is required in every environment and
      reaches APISIX's `limit-count` plugin as `redis_password`. **Both sides must hold the same
      value**: a mismatch makes the gateway answer 500 on every rate-limited route rather than
      quietly dropping the limit. A private network for it is still a deployment decision.
- [ ] **Notices are sent inside the request.** Concurrent since 2026-10-28, so a key rotation costs
      one SMTP round trip rather than four, but a hanging mail server still holds the request for up
      to 20 seconds and a failed notice is lost. The fix is an outbox table drained by the existing
      job runner, which already has advisory locking.

Two of these are one-line decisions — dropping Keycloak, and choosing a mail provider. The first two
are architectural and worth settling before a VAPT engagement rather than during one.
