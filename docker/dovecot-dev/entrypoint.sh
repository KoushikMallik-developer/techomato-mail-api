#!/bin/sh
set -eu
: "${MAIL_DB:?}" "${DB_PASSWORD:?}" "${MASTER_USER:?}" "${MASTER_PASSWORD:?}" "${MASTER_NETS:?}"
cat > /etc/dovecot/dovecot-sql.conf.ext <<SQL
driver = mysql
connect = host=mariadb-dev dbname=$MAIL_DB user=dovecot_dev password=$DB_PASSWORD
default_pass_scheme = SHA512-CRYPT
password_query = SELECT email AS user, password FROM virtual_users WHERE email = '%u'
user_query = SELECT 5000 AS uid, 5000 AS gid, '/var/vmail/%d/%n' AS home, 'maildir:/var/vmail/%d/%n/Maildir' AS mail FROM virtual_users WHERE email = '%u'
SQL
printf '%s:%s::::::allow_nets=%s\n' "$MASTER_USER" "$(doveadm pw -s SHA512-CRYPT -p "$MASTER_PASSWORD")" "$MASTER_NETS" \
  > /etc/dovecot/master-users-imap
# smtp: Postfix asks Dovecot (SASL) when Techomato Email sends through 587. Same entry; no other service gets one.
cp /etc/dovecot/master-users-imap /etc/dovecot/master-users-smtp
chown root:dovecot /etc/dovecot/dovecot-sql.conf.ext /etc/dovecot/master-users-imap /etc/dovecot/master-users-smtp
chmod 640 /etc/dovecot/dovecot-sql.conf.ext /etc/dovecot/master-users-imap /etc/dovecot/master-users-smtp
exec dovecot -F
