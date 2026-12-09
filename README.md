# emu-scim-ad-sync

emu-scim-ad-sync provisions **Active Directory** users and groups into **GitHub Enterprise Managed Users (EMU)** through GitHub's [SCIM REST API](https://docs.github.com/en/enterprise-cloud@latest/rest/enterprise-admin/scim). It's built for organizations that use **AD FS** for SAML single sign-on.

> [!CAUTION]
> **This is a community project. GitHub doesn't support it.** It's provided as-is under the MIT license, with no warranty.
> AD FS isn't one of GitHub's [partner identity providers](https://docs.github.com/en/enterprise-cloud@latest/admin/managing-iam/understanding-iam-for-enterprises/about-enterprise-managed-users). GitHub Support can help only with the GitHub side of a non-partner IdP setup, such as SCIM API behavior. It can't troubleshoot AD FS, Active Directory, or this tool.
> Test everything in a non-production enterprise first. Hard-deleting SCIM users can't be undone.

> [!TIP]
> **New here?** Follow the step-by-step setup guide at **https://beardofedu.github.io/emu-scim-ad-sync/**.

## Why this tool exists

AD FS is a SAML identity provider, so it handles authentication only. It has no provisioning or user-lifecycle API, which means it can't create, update, or suspend GitHub accounts. EMU requires every user to be provisioned through SCIM before they can sign in. This tool fills that gap:

```mermaid
flowchart LR
    AD[(Active Directory)] -- LDAPS read-only --> T[emu-scim-ad-sync]
    T -- SCIM REST API<br/>Users + Groups --> GH[GitHub EMU]
    AD --- ADFS[AD FS]
    ADFS -- SAML SSO<br/>NameID = SCIM userName --> GH
```

1. **Read**: the tool reads in-scope users and groups from AD over LDAPS, using a filter you control. A typical filter selects the nested members of a `GitHub-Users` group.
2. **Diff**: it compares that data with what GitHub's SCIM API already has. It matches users by `externalId` (AD `objectGUID`) first, then by `userName`.
3. **Apply**: it creates, updates, reactivates, and suspends (or optionally deletes) users. It then creates and updates SCIM groups and their memberships, so you can [connect them to GitHub teams](https://docs.github.com/en/enterprise-cloud@latest/admin/managing-iam/provisioning-user-accounts-with-scim/managing-team-memberships-with-identity-provider-groups).

AD FS keeps handling SAML sign-in. For a non-Entra IdP, GitHub links a SAML sign-in to a SCIM identity when **the SAML `NameID` equals the SCIM `userName`** ([docs](https://docs.github.com/en/enterprise-cloud@latest/rest/enterprise-admin/scim#mapping-of-saml-and-scim-data)). [docs/adfs.md](docs/adfs.md) explains how to configure the AD FS relying-party trust and claim rules so the values match.

## Features

- **Users**: maps `userName`, `externalId`, `name.givenName`, `name.familyName`, `name.formatted`, `displayName`, the primary work email, and `roles`.
- **Roles from AD groups**: assigns `user`, `guest_collaborator`, `enterprise_owner`, or `billing_manager` based on ordered group rules. The first match wins, and nested membership is supported.
- **Lifecycle**: AD-disabled accounts are suspended. Re-enabled accounts are reactivated. Users who leave scope are **soft-deprovisioned** (`active: false`) by default. Hard delete (`deprovision_mode: delete`) is opt-in.
- **Groups**: syncs AD groups to SCIM groups. Group names, member additions, and member removals are applied in batches of 100. Nested membership uses `LDAP_MATCHING_RULE_IN_CHAIN`.
- **Safe by default**: supports a dry run with a readable plan or a JSON plan. A deprovisioning guard checks an absolute count and a percentage, and it refuses to run when AD returns zero users. You can list protected usernames that the tool never touches.
- **Rate-limit aware**: user provisioning is paced (default 900 per hour, under GitHub's ~1,000 per hour guidance). Writes are spaced out. The client honors `Retry-After` and `X-RateLimit-Reset`, and it retries 429, secondary-rate-limit 403, and 5xx responses with backoff.
- **Two run modes**: `sync` runs once, for cron, Task Scheduler, or container jobs. `serve` runs as a long-lived loop and can write a JSON status file.
- **Idempotent**: running the tool repeatedly with no AD changes makes no API writes.
- **Structured JSON logs**, a configurable base URL for **GHE.com data residency**, and Docker image and systemd examples.

## Prerequisites

- **GitHub**: an enterprise with Enterprise Managed Users, signed in as the **setup user** (`SHORTCODE_admin`).
  - Enable **Open SCIM configuration** in enterprise settings.
  - Create a **personal access token (classic)** for the setup user with the **`scim:enterprise`** scope. GitHub recommends authenticating SCIM calls as the setup user, because other accounts are SCIM-managed and could lock you out.
  - Configure SAML SSO to AD FS (see [docs/adfs.md](docs/adfs.md)).
- **Active Directory**: a low-privilege service account that can read users and groups over **LDAPS** (port 636) or LDAP with StartTLS.
- **Runtime**: Python 3.10 or later, or Docker.

> [!IMPORTANT]
> Make this tool the only writer to your enterprise's SCIM API. Don't also run a partner IdP app or another script against the same enterprise.

## Install

```bash
git clone https://github.com/beardofedu/emu-scim-ad-sync.git
cd emu-scim-ad-sync
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install .
```

Or use Docker: `docker build -t emu-scim-ad-sync .`

## Configure

```bash
cp config.example.yaml config.yaml
export LDAP_BIND_PASSWORD='...'          # never put secrets in config.yaml
export GITHUB_SCIM_TOKEN='ghp_...'
```

[`config.example.yaml`](config.example.yaml) documents every setting. The most important settings are:

| Setting | Purpose |
| --- | --- |
| `ldap.user_filter` | Selects the AD users who should exist in GitHub. Anyone outside this filter is deprovisioned. |
| `mapping.user_name` (+ `user_name_suffix`, `lowercase_user_name`) | **Must equal the AD FS NameID.** Defaults to `userPrincipalName`. |
| `mapping.external_id` | A stable, immutable ID. Defaults to `objectGUID`, formatted as a GUID string. `objectSid` is also supported. |
| `roles.group_roles` | An ordered list of AD group DNs mapped to GitHub enterprise roles. |
| `groups.*` | Turns on AD group to SCIM group sync, and sets the base DN and filter for groups. |
| `github.enterprise` / `github.base_url` | The enterprise slug, and `https://api.github.com` or `https://api.SUBDOMAIN.ghe.com`. |
| `sync.deprovision_mode` | `suspend` (default), `delete` (irreversible), or `none` (log only). |
| `sync.max_deprovisions` / `max_deprovision_percent` | The safety guard. A run that exceeds either limit makes no changes and exits with code 3. |

You can override any setting with an environment variable named `EMU_SCIM__<SECTION>__<KEY>`, for example `EMU_SCIM__GITHUB__ENTERPRISE=acme`.

## Use

```bash
emu-scim-ad-sync -c config.yaml check                 # validate config, test LDAP + SCIM
emu-scim-ad-sync -c config.yaml sync --dry-run        # print the plan, change nothing
emu-scim-ad-sync -c config.yaml sync                  # apply once
emu-scim-ad-sync -c config.yaml serve --interval 1800 # run continuously
```

Example dry-run output:

```text
Plan: group_create=1, user_create=2, user_suspend=1, user_update=1
  user  create     ana@corp.example.com
  user  create     bo@corp.example.com
  user  update     cy@corp.example.com (displayName, roles)
  user  suspend    dee@corp.example.com [out_of_scope]
  group create     GH-Platform-Team (+14 members)
```

Other options:

- `--plan-json plan.json` saves the plan, for example for review or change-management records.
- `--allow-mass-deprovision` bypasses the safety guard after you've confirmed the plan.

For cron, Windows Task Scheduler, Docker, Kubernetes, and systemd setups, see [docs/running.md](docs/running.md).

## How the tool reconciles

| AD state | GitHub SCIM state | Action |
| --- | --- | --- |
| In scope, enabled | Missing | **Create** (POST) |
| In scope, enabled | Active, but attributes differ | **Update** (PUT full user) |
| In scope, enabled | Suspended | **Reactivate** (PUT with `active: true`) |
| In scope, disabled | Active | **Suspend** (PATCH `active: false`) |
| In scope, disabled | Missing or suspended | Nothing |
| Not in scope | Active | **Suspend**, or **delete** if `deprovision_mode: delete` |
| Not in scope | Suspended | Nothing, or **delete** if `deprovision_mode: delete` |

The tool provisions users before groups. Group membership includes only enabled, in-scope users. SCIM groups whose `externalId` isn't in AD scope are left alone, unless you set `groups.delete_unmanaged: true`.

The tool compares `userName` and email case-insensitively, so GitHub's normalization doesn't cause repeated updates. After a user is suspended, GitHub obfuscates their handle and email. The tool doesn't try to update suspended users until they're reactivated.

## Security notes

- **Secrets**: the config file only names the environment variables that hold secrets. Inject secrets from a vault, a Kubernetes Secret, or a `chmod 600` env file. Don't commit `config.yaml`; it's already in `.gitignore`.
- **The SCIM token is powerful**: it can create enterprise owners and suspend every user. Store it like a domain-admin credential, rotate it, and restrict which hosts can run the tool.
- **LDAP**: the tool refuses plain `ldap://` unless you use StartTLS. Keep `validate_tls: true` and supply your internal CA with `ldap.ca_cert_file`. The bind account needs only read access.
- **Least change**: the tool never modifies the setup user, because it isn't SCIM-provisioned. Add break-glass or other special accounts to `sync.protected_user_names`.
- **Blast radius**: keep the safety guard on. Review a `--dry-run` plan after any change to filters, base DNs, or attribute mapping. A wrong filter could otherwise suspend your whole enterprise.
- **Logs**: logs contain usernames and group names, but never tokens or passwords.

## Development

```bash
pip install -e '.[dev]'
ruff check src tests
pytest
```

The tests use a fake LDAP connection and mocked SCIM HTTP (`responses`), so they don't need AD or GitHub.

## References

- [Provisioning users and groups with SCIM using the REST API](https://docs.github.com/en/enterprise-cloud@latest/admin/managing-iam/provisioning-user-accounts-with-scim/provisioning-users-and-groups-with-scim-using-the-rest-api)
- [REST API endpoints for SCIM](https://docs.github.com/en/enterprise-cloud@latest/rest/enterprise-admin/scim)
- [Configuring SAML SSO for Enterprise Managed Users](https://docs.github.com/en/enterprise-cloud@latest/admin/managing-iam/configuring-authentication-for-enterprise-managed-users/configuring-saml-single-sign-on-for-enterprise-managed-users)
- [SAML configuration reference](https://docs.github.com/en/enterprise-cloud@latest/admin/managing-iam/iam-configuration-reference/saml-configuration-reference)

## License

[MIT](LICENSE)
