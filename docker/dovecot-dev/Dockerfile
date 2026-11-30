# DEV/TEST ONLY stand-in for the host Dovecot: same distro and version as production (Ubuntu 24.04,
# Dovecot 2.3.21), same SQL auth against the mailserver schema, and the master-user setup proposed in
# docs/PHASE2_SERVER_CHANGES.md. Never deployed: production uses the existing host Dovecot.
FROM ubuntu:24.04
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends dovecot-imapd dovecot-mysql \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd -g 5000 vmail && useradd -u 5000 -g vmail -d /var/vmail -M -s /usr/sbin/nologin vmail \
 && mkdir -p /var/vmail && chown vmail:vmail /var/vmail
COPY dovecot.conf /etc/dovecot/dovecot.conf
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
EXPOSE 143
CMD ["/entrypoint.sh"]
