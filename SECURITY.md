# Security Policy

## Supported versions

Security fixes are provided for the code on the `main` branch (Odoo 20.0 series). Older module versions kept in this repository for other Odoo series do not receive security fixes unless stated otherwise in a release note.

| Version | Supported |
| --- | --- |
| 20.0 (`main`) | Yes |
| 19.0 and older | No |

## Reporting a vulnerability

Please **do not open a public issue** for a security problem.

1. Use GitHub's private reporting: go to the **Security** tab of this repository and choose **Report a vulnerability**. The report stays private between you and the maintainers.
2. If that button is not available, contact the maintainer [@hongquangminh](https://github.com/hongquangminh) directly on GitHub and ask for a private channel before sharing details.

Include what you need for us to reproduce it: affected module and version, Odoo version, configuration, steps, impact, and any proof of concept. Do not include real customer data, credentials, or personal data.

## What to expect

- Acknowledgement within **3 business days**.
- Triage and severity assessment within **7 business days**.
- A fix or mitigation plan within **30 days** for high and critical issues, and a coordinated disclosure date agreed with you.
- Credit in the advisory or release notes if you want it.

We ask that you give us a reasonable window to fix the issue before publishing details. We will not take legal action against good-faith research that follows this policy, stays within this repository's scope, and does not access, modify or exfiltrate real data.

## Scope

In scope: the Odoo modules in this repository (`omni_*`), their controllers, RPC endpoints, access rules, record rules, and the data they expose.

Out of scope: vulnerabilities in Odoo core or third-party dependencies (report them upstream), issues that require an already-compromised administrator account, missing hardening headers on unrelated infrastructure, and social engineering.

## Handling secrets

Never post credentials, API keys, tokens or customer data in issues, pull requests or discussions. If a secret was committed by mistake, report it privately as above so it can be rotated and purged.
