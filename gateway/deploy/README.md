# Deploying the AequorOS Reporting Gateway (Coolify)

One Coolify **Docker Compose** application runs the gateway:
[`../docker-compose.prod.yml`](../docker-compose.prod.yml).

| Service | What it is | Public host |
| --- | --- | --- |
| `srg-gateway-migrate` | One-shot: migrates the schema as the owner, then exits | — |
| `srg-gateway-api` | API (port 8200): the institution API, the operator API, the supervisor API and the staff sign-in provider at `/idp` | The gateway host, routed by [`traefik-gateway.yml`](traefik-gateway.yml) with mutual TLS |
| `srg-gateway-portal` | AequorOS Portal (port 3100) for supervisors | The portal host, set as a Coolify domain |

The compose file follows the repository's Coolify rules (`deploy/README.md` at the
repository root): no variable interpolation anywhere in it, no bind mount, and no
bundled database.

## Before you start: where the keys live

`GATEWAY_KEY_STORE` decides who holds the receipt key, the audit key, the sign-in key,
the client-certificate CA and the key that encrypts authenticator secrets:

- **`file`**, the default outside production: files on the `gateway-keys` volume.
- **`transit`**: an OpenBao (or Vault) Transit engine. The private keys are created there
  and cannot be exported; the gateway sends a digest and receives a signature.

`GATEWAY_ENV=production` accepts only `transit` and does not start without it. Sandbox
accepts either. In sandbox the portal shows "Sandbox · not official filings". Start with
files, and follow [Moving the keys to a key service](#moving-the-keys-to-a-key-service)
when the service is ready.

## 1. Database

Use the managed Postgres; nothing in the compose file bundles one. Create a database,
an owner that migrates it, and a separate role the API connects as:

```sql
CREATE ROLE srg_owner LOGIN PASSWORD 'choose-a-strong-password';
CREATE ROLE srg_api LOGIN PASSWORD 'choose-another-strong-password';
CREATE DATABASE srg_gateway OWNER srg_owner;
```

The migrations grant `srg_api` only what the API needs. It never gets UPDATE, DELETE
or TRUNCATE on the audit chain, and never DELETE on filed evidence. Triggers refuse
those changes as well.

## 2. The Coolify application

New resource → **Docker Compose** from this repository:

- Base Directory: `/gateway`
- Docker Compose Location: `/docker-compose.prod.yml`
- Domains: set the portal host on `srg-gateway-portal`, container port **3100**. Give
  `srg-gateway-api` **no domain**: its host is routed in step 6.

## 3. Environment variables (Coolify → Environment Variables)

| Variable | Value | Read by |
| --- | --- | --- |
| `GATEWAY_ENV` | `sandbox` | all |
| `GATEWAY_DATABASE_URL` | `postgresql+psycopg://srg_api:…@<db-host>:<port>/srg_gateway?sslmode=require` | API |
| `GATEWAY_MIGRATION_DATABASE_URL` | the same database as `srg_owner` | migrate only (blanked for the others) |
| `GATEWAY_DB_APP_ROLE` | `srg_api` | migrate: the role it grants |
| `GATEWAY_BASE_URL` | `https://<gateway host>`: issuer of access tokens and of the sign-in provider | API |
| `GATEWAY_OIDC_ISSUER` | `https://<gateway host>/idp` | portal (the API reads its own `/idp` as its own provider) |
| `GATEWAY_OIDC_CLIENT_ID` | `srg-portal` | portal: **required** outside local/test |
| `GATEWAY_IDP_REDIRECT_PREFIXES` | `https://<portal host>/` | API: where sign-in may return |
| `GATEWAY_PORTAL_BASE_URL` | `https://<portal host>` | portal |
| `GATEWAY_PORTAL_SESSION_SECRET` | at least 32 random characters (`openssl rand -base64 48`) | portal (blanked for the others) |
| `GATEWAY_TRUSTED_PROXIES` | the proxy's network, from step 6 | API |
| `GATEWAY_OPERATOR_CLIENTS` | from step 5 | API |

`GATEWAY_API_URL` is set in the compose file itself. The portal reaches the API over
the application's private network, never through the public host.

## 4. First deploy, return definitions and supervisor accounts

Deploy. The migrate service runs first. On its first start the API writes the receipt
and audit keys to the `gateway-keys` volume, and `/health/ready` turns healthy.

In Coolify, open a terminal on `srg-gateway-api` and publish the return definitions.
They are definitions only, with no institutions, filings or queries:

```bash
python -m app.seed --definitions-only
```

Create each supervisor's account. The command reads the password from standard
input, so it stays out of shell history:

```bash
python -m app.idp create --email name@example.org --name "Full Name" --group srg-senior-supervisors --password-stdin
```

Groups: `srg-supervisors`, `srg-senior-supervisors`, `srg-returns-policy`,
`srg-access-approvers`, `srg-internal-audit`. Other account commands:
`python -m app.idp list|set-password|disable|enable|reset-mfa`.

**Every account needs an authenticator app.** At the first sign-in, after the password,
the person scans a QR code with their app, confirms a code and saves ten recovery codes.
Every later sign-in asks for a code. This cannot be switched off outside local and test.

- Whoever signs in first with a new password sets up the authenticator. Give the password
  to the person directly, and check with them that the set-up was theirs:
  `python -m app.idp list` shows who has one.
- Lost phone: a recovery code signs in once and can set up a new authenticator.
- Lost phone and no recovery code: confirm who is asking by another channel, then run
  `python -m app.idp reset-mfa --email name@example.org`. The next sign-in sets up a new
  authenticator. If the password may be known to someone else, set a new one first.
- Five wrong passwords or codes lock the account for 15 minutes. After 30 wrong codes
  without a right one it stays closed until `python -m app.idp enable --email …`. That
  many means someone has the password, so set a new password as well.

## 5. Issue the AequorOS operator

Outside local/test no development operator exists. The AequorOS platform enrols banks
through an operator client that this gateway's CA issues. Run this on the server host
itself, not in a Coolify terminal, so the archive lands on the host:

```bash
docker ps --filter name=srg-gateway-api --format '{{.Names}}'
```

```bash
docker exec -i <that container> python -m app.enrolment.issue_operator --client-id aequoros-platform --organisation "AequorOS platform" > aequoros-operator.tar
```

The archive holds the operator's private key. The gateway keeps no copy, and the
issue is recorded in its audit log. This first issue also creates the gateway's CA.
Print the entry for the API's configuration:

```bash
tar -xOf aequoros-operator.tar aequoros-platform/gateway-operator-client.json
```

Set `GATEWAY_OPERATOR_CLIENTS` to that JSON on one line. It is the list, with the
square brackets.

## 6. Mutual TLS at the proxy

Banks and the operator authenticate with client certificates. Traefik (Coolify's
proxy) checks each certificate against the gateway's CA and forwards it to the API.

1. Copy the CA certificate to where the proxy reads it:

   ```bash
   docker exec <api container> cat /var/lib/gateway/keys/ca/gateway-ca.crt.pem | sudo tee /data/coolify/proxy/srg-gateway-ca.pem
   ```

2. Find the application's network and check that the proxy is attached to it:

   ```bash
   docker inspect <api container> -f '{{range $name, $n := .NetworkSettings.Networks}}{{$name}}{{"\n"}}{{end}}'
   ```

   ```bash
   docker network inspect <that network> -f '{{range .IPAM.Config}}{{.Subnet}}{{end}} {{range .Containers}}{{.Name}} {{end}}'
   ```

   `coolify-proxy` must be in the list. Set `GATEWAY_TRUSTED_PROXIES` to the subnet
   printed. The API trusts the certificate header only from that network.

3. Servers → Proxy → **Dynamic Configurations** → add [`traefik-gateway.yml`](traefik-gateway.yml)
   as `srg-gateway.yaml`, with both `gateway.example.com` replaced by the gateway
   host. It uses Coolify's default entry points (`http`, `https`) and certificate
   resolver (`letsencrypt`); if your proxy configuration names them differently,
   match it.

4. Redeploy the gateway application, so the API reads `GATEWAY_OPERATOR_CLIENTS` and
   `GATEWAY_TRUSTED_PROXIES`.

5. Check the proxy reaches the API by its service name:

   ```bash
   docker exec coolify-proxy wget -qO- http://srg-gateway-api:8200/health/live
   ```

## 7. Connect AequorOS

1. Create the operator volume on the host **before** the next AequorOS deploy. The
   AequorOS compose declares it external, and a missing external volume fails the
   deploy:

   ```bash
   docker volume create aequoros-reporting-gateway-operator
   ```

2. Load the archive into it, owned by the user `risk-operator` runs as. Find that
   user with `docker exec <risk-operator container> id`.

   ```bash
   docker run --rm -i -v aequoros-reporting-gateway-operator:/d alpine:3.20 sh -c 'tar -x -C /d && chown -R <uid>:<gid> /d && chmod 700 /d/aequoros-platform && chmod 600 /d/aequoros-platform/client.key.pem' < aequoros-operator.tar
   ```

3. In the AequorOS application's environment variables:

   | Variable | Value |
   | --- | --- |
   | `REPORTING_GATEWAY_URL` | `https://<gateway host>` |
   | `REPORTING_GATEWAY_OPERATOR_DIR` | `/run/reporting-gateway-operator/aequoros-platform` |
   | `REPORTING_GATEWAY_ENVIRONMENT` | `production`: banks enrolled as `sandbox` file practice runs, which the portal does not list |

4. Redeploy AequorOS, then delete the archive from the host:

   ```bash
   shred -u aequoros-operator.tar
   ```

## 8. Verify

- `https://<gateway host>/health/ready` answers `{"status":"ok", …}` with the
  database, the schema, the keys and the key for stored secrets `ok`.
- A certificate the gateway did not issue fails the TLS handshake. Create a
  self-signed one and present it:

  ```bash
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout self.key -out self.crt -subj /CN=test -days 1
  ```

  ```bash
  curl --cert self.crt --key self.key https://<gateway host>/health/live
  ```

  The handshake is refused.
- Staff console → the tenant → **AequorOS Reporting Gateway → Enrol on the gateway**,
  for one bank. The bank shows as connected.
- Sign in to the portal with an account from step 4.

## Backups

**The `gateway-keys` volume is irreplaceable.** It holds the receipt key, which every
receipt ever issued is verified against, the audit key, the CA, which every bank
and operator certificate chains to, and the key that encrypts authenticator secrets
(`gateway-secrets-2026-q4.key`, made at the first start of the release that introduced
it). If it is lost, receipts can no longer be verified
and every institution must be enrolled again. Back it up after step 5, after the upgrade
that adds the secrets key, and after any key rotation, encrypted and off the host:

```bash
docker run --rm -v <the gateway-keys volume>:/k alpine:3.20 tar -c -C /k . > gateway-keys.tar
```

Find the volume's full name with `docker volume ls | grep gateway-keys`. Back up the
database with your usual Postgres backups (`pg_dump`).

## Operating notes

- **One API replica.** The scheduler (audit-chain verification every 30 minutes,
  validation sweep) runs inside the API process, so a second replica runs every job
  twice.
- **Upgrades:** redeploy. Migrations run before the API starts. `/health/ready` is not
  ready on a schema older than the release, and accepts a newer one.
- **Do not migrate ahead of the deploy.** Once a database is at a newer revision, an older
  release that is still running carries on, but it can no longer be *deployed*: its
  migrate service stops with `Can't locate revision`, and the API waits for it.
- **The upgrade to migration 0004** ends every portal session opened with a password alone.
  Each person signs in again and sets up an authenticator.
- **Two gateways on one database** (a developer's beside the deployed one) need the same
  `gateway-secrets-2026-q4.key`. With different keys, a person who set up an authenticator
  on one cannot sign in on the other.
- **The operator certificate** lasts two years. To replace it, issue a new client id
  (for example `aequoros-platform-2`) and add its entry to `GATEWAY_OPERATOR_CLIENTS`
  beside the old one. Then load it and point `REPORTING_GATEWAY_OPERATOR_DIR` at it.
  Remove the old entry last.
- **Bank certificates** are renewed by AequorOS before expiry (the console action
  and the scheduled check). Nothing on this server needs doing for them.

## Moving the keys to a key service

What changes: from this point the receipt, audit and sign-in keys and the CA key are used
without ever being on the gateway's disk. What does not: every receipt, audit entry and
client certificate made before stays valid, because the gateway keeps the old *public*
keys and the proxy keeps trusting the old CA.

### What this is, and what makes it hardware-backed

**Transit is not an HSM.** It is software custody: the keys are encrypted on the OpenBao
server's disk, are held in that server's memory while it is unsealed, and cannot be
exported through its API. That protects them from anyone who takes over the gateway, its
volume or its database. It does not protect them from whoever controls the OpenBao server.

- **The seal** decides what protects the stored keys. With the default (Shamir) seal,
  that is the people holding the unseal shares. With a **PKCS#11 or cloud-KMS seal**, the
  key that unlocks everything is in an HSM, and stolen OpenBao storage is useless without
  that HSM. This is the configuration meant by "hardware-backed" here, and it is a setting
  of the OpenBao server, not of the gateway. The gateway cannot see or check it.
- **Signing still happens in OpenBao's memory**, even with an HSM seal. If the Bank
  requires that the signature itself is computed inside an HSM, Transit does not meet
  that. It needs a PKCS#11 key provider behind the same `KeyProvider` interface, which is
  not built.

Run OpenBao on a different host from the gateway, with its audit device on, storage
backed up, and administrators who are not the gateway's. The gateway shares no key or
credential with AequorOS: if both use one OpenBao, give the gateway its own mount, policy
and role.

Deploy the release that contains these commands first, still on files, and let people
sign in on it. Then plan a short window: sign-in is closed between steps 5 and 6.

### 1. Prepare OpenBao

As an OpenBao administrator. Names may differ if the settings below match them.

```bash
bao secrets enable transit
bao write -f transit/keys/gateway-receipt type=ecdsa-p256
bao write -f transit/keys/gateway-audit type=ecdsa-p256
bao write -f transit/keys/gateway-idp type=ecdsa-p256
bao write -f transit/keys/gateway-client-ca type=ecdsa-p256
bao write -f transit/keys/gateway-secrets type=aes256-gcm96
```

Leave `exportable`, `allow_plaintext_backup` and `deletion_allowed` at `false`. The
gateway refuses a key with any of them on.

The policy, saved as `gateway.hcl`. It can use the keys and change none of them:

```hcl
path "transit/keys/gateway-receipt" { capabilities = ["read"] }
path "transit/keys/gateway-audit" { capabilities = ["read"] }
path "transit/keys/gateway-idp" { capabilities = ["read"] }
path "transit/keys/gateway-client-ca" { capabilities = ["read"] }
path "transit/keys/gateway-secrets" { capabilities = ["read"] }
path "transit/sign/gateway-receipt/sha2-256" { capabilities = ["update"] }
path "transit/sign/gateway-audit/sha2-256" { capabilities = ["update"] }
path "transit/sign/gateway-idp/sha2-256" { capabilities = ["update"] }
path "transit/sign/gateway-client-ca/sha2-256" { capabilities = ["update"] }
path "transit/encrypt/gateway-secrets" { capabilities = ["update"] }
path "transit/decrypt/gateway-secrets" { capabilities = ["update"] }
```

```bash
bao policy write reporting-gateway gateway.hcl
bao auth enable approle
bao write auth/approle/role/reporting-gateway token_policies=reporting-gateway token_ttl=20m token_max_ttl=1h secret_id_bound_cidrs=<gateway host>/32 token_bound_cidrs=<gateway host>/32
```

### 2. Give the gateway its credentials

They go on the `gateway-keys` volume, as files. The gateway reads them at each sign-in to
OpenBao, so a replaced secret id needs no restart. On the server host:

```bash
docker exec <api container> mkdir -p -m 700 /var/lib/gateway/keys/service
bao read -field=role_id auth/approle/role/reporting-gateway/role-id | docker exec -i <api container> sh -c 'umask 077; cat > /var/lib/gateway/keys/service/role-id'
bao write -f -field=secret_id auth/approle/role/reporting-gateway/secret-id | docker exec -i <api container> sh -c 'umask 077; cat > /var/lib/gateway/keys/service/secret-id'
```

If OpenBao's TLS certificate is from a private CA, copy that CA certificate to
`/var/lib/gateway/keys/service/openbao-ca.pem` the same way.

### 3. Back up, and keep the old public keys

Back up the volume ([Backups](#backups)). Then, while the gateway still runs on files:

```bash
docker exec <api container> sh -c 'python -m app.keys export-public > /var/lib/gateway/keys/retired-keys.json'
```

**Do not skip this.** Without that file every receipt and audit entry signed so far reads
as not verifiable. It holds public keys only.

### 4. Make the new CA certificate

The CA key is new, so the CA certificate is too. This uses the new settings for one
command and leaves the running gateway as it is:

```bash
docker exec -e GATEWAY_KEY_STORE=transit -e GATEWAY_TRANSIT_ADDRESS=https://<openbao host>:8200 -e GATEWAY_TRANSIT_ROLE_ID_FILE=/var/lib/gateway/keys/service/role-id -e GATEWAY_TRANSIT_SECRET_ID_FILE=/var/lib/gateway/keys/service/secret-id -e GATEWAY_TRANSIT_CA_FILE=/var/lib/gateway/keys/service/openbao-ca.pem <api container> python -m app.enrolment.create_ca > gateway-ca-new.pem
```

Leave out `GATEWAY_TRANSIT_CA_FILE` if OpenBao's certificate is publicly trusted.

```bash
docker exec -i <api container> sh -c 'cat > /var/lib/gateway/keys/service/gateway-ca.crt.pem' < gateway-ca-new.pem
```

Have the proxy trust **both** CAs, so certificates issued before keep working:

```bash
cat gateway-ca-new.pem | sudo tee -a /data/coolify/proxy/srg-gateway-ca.pem
```

### 5. Switch

Set these in Coolify and redeploy:

| Variable | Value |
| --- | --- |
| `GATEWAY_KEY_STORE` | `transit` |
| `GATEWAY_TRANSIT_ADDRESS` | `https://<openbao host>:8200` |
| `GATEWAY_TRANSIT_CA_FILE` | `/var/lib/gateway/keys/service/openbao-ca.pem`, only for a private CA |
| `GATEWAY_TRANSIT_ROLE_ID_FILE` | `/var/lib/gateway/keys/service/role-id` |
| `GATEWAY_TRANSIT_SECRET_ID_FILE` | `/var/lib/gateway/keys/service/secret-id` |
| `GATEWAY_TRANSIT_CA_CERTIFICATE_FILE` | `/var/lib/gateway/keys/service/gateway-ca.crt.pem` |
| `GATEWAY_RETIRED_KEYS_FILE` | `/var/lib/gateway/keys/retired-keys.json` |

Only if your names differ: `GATEWAY_TRANSIT_MOUNT`, `GATEWAY_TRANSIT_APPROLE_MOUNT`,
`GATEWAY_TRANSIT_NAMESPACE`, `GATEWAY_TRANSIT_SECRETS_KEY`, and
`GATEWAY_TRANSIT_{RECEIPT,AUDIT,IDP,CA}_KEY`, each as `name@version`.

Then complete the move. This re-encrypts the authenticator secrets, so that nobody has to
set up their app again, and records the new keys and CA in the audit log. Until it has
run, people who have an authenticator cannot sign in:

```bash
docker exec <api container> python -m app.keys complete-move
```

### 6. Check, then remove the old private keys

- `/health/ready` shows `keys`, `certificate_authority` and `secrets` as `ok`. Each is a
  real call to OpenBao.
- `/v1/.well-known/jwks.json` lists `gateway-receipt-v1` and the old key.
- In the portal, an old receipt verifies and the audit log reports an intact chain.
- A bank enrolled before the move still connects, and "Enrol on the gateway" works for one.

Keep the encrypted backup, then delete the private keys from the volume:
`gateway-receipt-2026-q4.pem`, `gateway-audit-2026-q4.pem`, `dev-oidc-2026-q4.pem`,
`gateway-secrets-2026-q4.key` and `ca/gateway-ca.key.pem`. Until you do, the old keys can
still be copied from it. Each bank moves to the new CA when its certificate is renewed;
take the old CA out of the proxy's file after the last one has.

**Going back** is possible until those files are deleted: export the public keys again
(the file then holds both sets), set `GATEWAY_KEY_STORE=file`, redeploy, and have each
person set up their authenticator again after `reset-mfa`.

### If the key service is down

The gateway fails closed. It keeps running, `/health/ready` turns unavailable, and filings,
sign-ins and decisions are refused with a 503 and nothing recorded; banks' software
retries with the same idempotency key. Receipts and the audit log can still be verified.
An unsealed OpenBao is now needed for the gateway to work, so its restart procedure and
its unseal share holders belong in the on-call plan.

### Rotating a key

```bash
bao write -f transit/keys/gateway-receipt/rotate
```

Within five minutes the gateway publishes version 2 and still signs with version 1. Once
every reader has the new key, set `GATEWAY_TRANSIT_RECEIPT_KEY=gateway-receipt@2` and
redeploy. Never raise a signing key's `min_decryption_version` or trim its versions: old
signatures are checked against them. A new version of the **CA** key also needs a new CA
certificate (step 4).

## Production

`GATEWAY_ENV=production` needs:

1. The key service above (`GATEWAY_KEY_STORE=transit`), with the seal the Bank requires.
2. `GATEWAY_API_URL` over https. The portal refuses plain http in production, and the
   compose file sets the application's internal http address. That TLS is **not set up**
   by this deployment, so `production` cannot be switched on with this compose file as it
   is.
