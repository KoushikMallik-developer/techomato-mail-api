# Phase 4 — sending: no Postfix change

Status: **no server change in this phase.** The only server step for sending is one extra Dovecot
file, `/etc/dovecot/master-users-smtp`, listed in `docs/PHASE2_SERVER_CHANGES.md` §2c.

Techomato Email sends through your existing submission service: browser → Techomato Email API → **Postfix 587** → Rspamd
milter → Brevo relay. It never bypasses Postfix and never talks to Brevo directly.

## How the API logs in to 587

Port 587 already authenticates with Dovecot SASL (`smtpd_sasl_type = dovecot`). The API logs in as the
signed-in user through the master user, exactly as it does for IMAP:

```
AUTH PLAIN  user@techomato.com*email-master  <master password>
```

* Dovecot checks the master password against `/etc/dovecot/master-users-smtp`, and only accepts it from
  `172.30.0.0/24` (`allow_nets`). Postfix passes the client IP to Dovecot, so a master login to 587 from
  the internet fails even with the right password.
* `pass = yes` still requires the target mailbox to exist in `virtual_users`.
* TLS: the API connects to `mail.techomato.com:587` with STARTTLS and verifies the certificate. In the
  production compose file that name resolves to `172.30.0.1`, the host, so traffic stays on the bridge.

## Who decides the sender

Your 587 has no `smtpd_sender_login_maps`, so Postfix lets any authenticated client send as any
address. That is true today for Thunderbird users too, and this phase doesn't change it. On the Techomato Email
side the API always sets `From` and the envelope sender to the signed-in user's own address. The request
body cannot set them; there is a test for this. Per-user limits (10 recipients/day at other domains by default, none for @techomato.com; 50 per
message, 25 MB) and a `sending_disabled` switch are enforced in the API.

If you later want Postfix itself to enforce the sender for every client, that's a `main.cf` change
(`smtpd_sender_login_maps` + `reject_sender_login_mismatch`) with its own review. Techomato Email already works
with it, because it logs in as the same address it sends from.

## What does not change

`main.cf`, `master.cf`, the Brevo relay, Rspamd, TLS certificates, firewall, existing mailboxes and
queues. Techomato Email mail takes the same `cleanup` → milter → `relayhost` path as Thunderbird mail, so Rspamd
signs and scans it the same way.

## Verify (once deployed)

```bash
sudo doveadm auth test -x service=smtp -x rip=172.30.0.10 'you@techomato.com*email-master' '<master pw>'  # succeeds
sudo doveadm auth test -x service=smtp -x rip=203.0.113.5 'you@techomato.com*email-master' '<master pw>'  # fails
```

Then send one message from Techomato Email and check `journalctl -u postfix | grep sasl_username=`. The line
should show `sasl_username=you@techomato.com*email-master`, followed by `status=sent` via Brevo.

## Rollback

`sudo rm /etc/dovecot/master-users-smtp && sudo systemctl reload dovecot`. Techomato Email can then still read
mail but not send.

## Environment for the API

```
SUBMISSION_HOST=mail.techomato.com
SUBMISSION_PORT=587
SUBMISSION_STARTTLS=true
SUBMISSION_VERIFY_TLS=true
```

System mail (verification and reset emails) also goes through 587, logged in as an ordinary
`no-reply@techomato.com` mailbox. Create it like any other mailbox (runbook A4) and put its password in
`SMTP_PASSWORD`.
