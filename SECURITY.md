# Security Policy

## Supported versions

Security fixes are provided for the code on the `main` branch (Odoo 20.0 series). Older module versions kept in this repository for other Odoo series do not receive security fixes unless stated otherwise in a release note.

| Version | Supported |
| --- | --- |
| 20.0 (`main`) | Yes |
| 19.0 and older | No |

## Reporting a vulnerability

Please **do not open a public issue, pull request or discussion** for a security problem.

- **Telegram:** message [@hongquangminh](https://t.me/hongquangminh). This reaches the maintainer directly and is the fastest channel for a first contact. Do not send customer data, credentials or full proof-of-concept payloads there.
- **Email:** **minhhq@arrowhitech.com** with the subject `Security: <module>`. Use it for reports that include customer data, attachments or a full proof of concept.
- If GitHub private vulnerability reporting is enabled for this repository, you may also use the **Security** tab and **Report a vulnerability**; treat it as an additional channel, not the only one.

Both channels above reach the repository maintainer. If you get no reply inside the acknowledgement window below, resend on the other channel.

Include what is needed to reproduce: affected module and version, Odoo version, configuration, steps, impact and any proof of concept. Never include real customer data, credentials or personal data.

## What we treat as a security issue

- **Authentication and authorization:** bypassing login, session or role checks; privilege escalation.
- **Odoo ACL and record rules:** missing or permissive `ir.model.access`, record rules that do not filter by company or user, groups that expose more than intended.
- **`sudo()` abuse:** calls without a business check, or calls that widen what the caller can read or write.
- **Cross-company leakage:** records from another company being visible or writable, missing `company_id` filters.
- **Injection and web:** SQL injection, unsafe `eval`, XSS in controllers, templates or reports, CSRF exemptions, unrestricted RPC endpoints.
- **API keys, access tokens and secrets:** committed secrets, tokens written to logs or URLs, tokens that cannot be rotated.
- **Webhook verification:** callbacks accepted without a signature check, or signatures compared in a way that can be bypassed.
- **Customer data in logs:** raw payloads, phone numbers, addresses or payment details written to log lines, error messages or chatter.
- **Replay attacks:** missing timestamp or nonce checks, reusable one-time tokens.
- **Dependency use:** a known CVE in a dependency where our pinning, bundling or upgrade path leaves an affected version in use.

## How we handle a report

- Acknowledgement within **3 business days**.
- Triage and severity assessment within **7 business days**.
- A fix or mitigation plan within **30 days** for high and critical issues, with a coordinated disclosure date agreed with you.
- Credit in the advisory or release notes if you want it.

We ask for a reasonable window to fix the issue before details are published. We will not take legal action against good-faith research that follows this policy, stays inside the scope below, and does not access, modify or exfiltrate real data.

## Scope

In scope: the Odoo modules in this repository (`omni_*`), their controllers, RPC endpoints, access rules, record rules and the data they expose, and the way this repository pins, bundles and upgrades its dependencies.

Out of scope: defects inside Odoo core or a third-party library that exist independently of how this repository pins, bundles or uses it (report those upstream); issues that require an already-compromised administrator account, missing hardening on unrelated infrastructure, and social engineering.

## Handling secrets

Never post credentials, API keys, tokens or customer data in issues, pull requests or discussions. If a secret was committed by mistake, report it privately as above so it can be rotated and purged.
