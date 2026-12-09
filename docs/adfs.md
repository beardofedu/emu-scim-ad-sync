# Configuring AD FS for GitHub Enterprise Managed Users

AD FS is a SAML identity provider only; it has no provisioning API. In this setup:

- **AD FS** authenticates users to GitHub with SAML SSO.
- **emu-scim-ad-sync** reads Active Directory over LDAPS and provisions users and groups through GitHub's SCIM API.

GitHub links a SAML sign-in to a SCIM identity by matching the **SAML `NameID`** with the **SCIM `userName`**. This is the rule for every IdP except Entra ID. See [Mapping of SAML and SCIM data](https://docs.github.com/en/enterprise-cloud@latest/rest/enterprise-admin/scim#mapping-of-saml-and-scim-data).

> [!IMPORTANT]
> The AD attribute in `mapping.user_name` (with any `user_name_suffix` or lowercasing) must produce the exact value that AD FS sends as the NameID. If they don't match, users can't sign in, or they get linked to the wrong identity.

## 1. Add GitHub as a relying-party trust

Replace `ENTERPRISE` with your enterprise slug. For GHE.com (data residency), use `https://SUBDOMAIN.ghe.com/enterprises/SUBDOMAIN/...`.

| Value | Example |
| --- | --- |
| SP metadata | `https://github.com/enterprises/ENTERPRISE/saml/metadata` |
| SP entity ID (relying-party identifier) | `https://github.com/enterprises/ENTERPRISE` |
| ACS URL (SAML 2.0 POST endpoint) | `https://github.com/enterprises/ENTERPRISE/saml/consume` |

PowerShell on the AD FS server:

```powershell
Add-AdfsRelyingPartyTrust `
  -Name "GitHub EMU" `
  -MetadataUrl "https://github.com/enterprises/ENTERPRISE/saml/metadata" `
  -AccessControlPolicyName "Permit specific group" `
  -AccessControlPolicyParameters @{ GroupParameter = @("CORP\GitHub-Users") } `
  -SignatureAlgorithm "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"
```

If AD FS can't reach the metadata URL, create the trust manually with the identifier and ACS URL above.

Use the **same AD group** in the access-control policy and in `ldap.user_filter`. That way, the users who can sign in are the same users who get provisioned.

## 2. Issue a NameID that matches the SCIM `userName`

### Option A: `userPrincipalName` (default `mapping.user_name`)

Save these rules as `github-claims.txt`:

```text
@RuleName = "Get UPN from AD"
c:[Type == "http://schemas.microsoft.com/ws/2008/06/identity/claims/windowsaccountname", Issuer == "AD AUTHORITY"]
 => add(store = "Active Directory",
        types = ("http://schemas.xmlsoap.org/ws/2005/05/identity/claims/upn"),
        query = ";userPrincipalName;{0}", param = c.Value);

@RuleName = "UPN as persistent NameID"
c:[Type == "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/upn"]
 => issue(Type = "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/nameidentifier",
          Issuer = c.Issuer, OriginalIssuer = c.OriginalIssuer, Value = c.Value,
          ValueType = c.ValueType,
          Properties["http://schemas.xmlsoap.org/ws/2005/05/identity/claimproperties/format"]
            = "urn:oasis:names:tc:SAML:2.0:nameid-format:persistent");
```

Apply them:

```powershell
Set-AdfsRelyingPartyTrust -TargetName "GitHub EMU" -IssuanceTransformRulesFile .\github-claims.txt
```

### Option B: `sAMAccountName` plus a suffix

If you set `mapping.user_name: sAMAccountName` and `mapping.user_name_suffix: "@corp.example.com"`, build the same value in AD FS:

```text
@RuleName = "Get sAMAccountName"
c:[Type == "http://schemas.microsoft.com/ws/2008/06/identity/claims/windowsaccountname", Issuer == "AD AUTHORITY"]
 => add(store = "Active Directory", types = ("urn:corp:samaccountname"),
        query = ";sAMAccountName;{0}", param = c.Value);

@RuleName = "sAMAccountName@suffix as persistent NameID"
c:[Type == "urn:corp:samaccountname"]
 => issue(Type = "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/nameidentifier",
          Value = c.Value + "@corp.example.com",
          Properties["http://schemas.xmlsoap.org/ws/2005/05/identity/claimproperties/format"]
            = "urn:oasis:names:tc:SAML:2.0:nameid-format:persistent");
```

> [!NOTE]
> Don't use the `transient` NameID format. GitHub would re-link the account on every sign-in.
> If you set `mapping.lowercase_user_name: true`, make sure AD FS sends lowercase values too. You can lowercase the values in AD, or use a custom attribute store.

### Username normalization

GitHub turns the SCIM `userName` into a handle, such as `jdoe@corp.example.com` → `jdoe_SHORTCODE`. Before you roll out, review [Username considerations for external authentication](https://docs.github.com/en/enterprise-cloud@latest/admin/managing-iam/iam-configuration-reference/username-considerations-for-external-authentication). This helps you avoid handle collisions, for example between `jdoe@corp.example.com` and `jdoe@sub.corp.example.com`.

## 3. Configure SAML in GitHub

Sign in as the **setup user** (`SHORTCODE_admin`). Then go to **Enterprise settings → Authentication security → Require SAML authentication** and enter:

| GitHub field | AD FS value |
| --- | --- |
| Sign on URL | `https://adfs.corp.example.com/adfs/ls/` |
| Issuer | `http://adfs.corp.example.com/adfs/services/trust` (see `Get-AdfsProperties \| Select Identifier`) |
| Public certificate | AD FS token-signing certificate, Base-64 encoded |
| Signature / digest | RSA-SHA256 / SHA256 |

Test the SAML configuration before you save it. Then download and store the recovery codes. See [Configuring SAML single sign-on for Enterprise Managed Users](https://docs.github.com/en/enterprise-cloud@latest/admin/managing-iam/configuring-authentication-for-enterprise-managed-users/configuring-saml-single-sign-on-for-enterprise-managed-users).

## 4. Enable open SCIM and create the token

1. As the setup user, go to **Enterprise settings → Authentication security** and enable **Open SCIM configuration**.
2. Still signed in as the setup user, create a **personal access token (classic)** with the `scim:enterprise` scope. Give it no expiration, or rotate it on a schedule. Store it in your secret manager and expose it to the tool as `GITHUB_SCIM_TOKEN`.

See [Provisioning users and groups with SCIM using the REST API](https://docs.github.com/en/enterprise-cloud@latest/admin/managing-iam/provisioning-user-accounts-with-scim/provisioning-users-and-groups-with-scim-using-the-rest-api).

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| "Your account has not been provisioned" after SAML sign-in | NameID doesn't equal the SCIM `userName`. Compare the SAML response (for example, with a SAML tracer) with `emu-scim-ad-sync sync --dry-run` output. |
| A user signs in as the wrong account | Two AD accounts produce the same NameID. Make `mapping.user_name` unique. |
| SAML test fails with a signature error | AD FS isn't signing with SHA-256, or you uploaded the wrong certificate. Try `Set-AdfsRelyingPartyTrust -TargetName "GitHub EMU" -SamlResponseSignature MessageAndAssertion`. |
| `check` returns 401/403 from SCIM | The token isn't from the setup user, is missing `scim:enterprise`, or open SCIM isn't enabled. |
