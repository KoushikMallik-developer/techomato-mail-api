-- DEVELOPMENT / TEST ONLY. A stand-in for the production `mailserver` database so provisioning can be
-- exercised without touching the real server. Schema copied verbatim from production (2026-11-30).
-- The email_provisioner grants below are exactly the ones proposed for production.

CREATE DATABASE IF NOT EXISTS mailserver CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE DATABASE IF NOT EXISTS mailserver_test CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE mailserver;  -- procedures live in a database

DELIMITER //
CREATE PROCEDURE make_schema(IN db VARCHAR(64))
BEGIN
  SET @s = CONCAT('CREATE TABLE `', db, '`.`virtual_domains` (
    `id` int(11) NOT NULL AUTO_INCREMENT, `name` varchar(255) NOT NULL,
    PRIMARY KEY (`id`), UNIQUE KEY `name` (`name`)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci');
  PREPARE st FROM @s; EXECUTE st; DEALLOCATE PREPARE st;
  SET @s = CONCAT('CREATE TABLE `', db, '`.`virtual_users` (
    `id` int(11) NOT NULL AUTO_INCREMENT, `domain_id` int(11) NOT NULL,
    `email` varchar(255) NOT NULL, `password` varchar(255) NOT NULL,
    PRIMARY KEY (`id`), UNIQUE KEY `email` (`email`), KEY `domain_id` (`domain_id`),
    CONSTRAINT `virtual_users_ibfk_1` FOREIGN KEY (`domain_id`) REFERENCES `virtual_domains` (`id`) ON DELETE CASCADE
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci');
  PREPARE st FROM @s; EXECUTE st; DEALLOCATE PREPARE st;
  SET @s = CONCAT('CREATE TABLE `', db, '`.`virtual_aliases` (
    `id` int(11) NOT NULL AUTO_INCREMENT, `domain_id` int(11) NOT NULL,
    `source` varchar(255) NOT NULL, `destination` varchar(255) NOT NULL,
    PRIMARY KEY (`id`), KEY `domain_id` (`domain_id`),
    CONSTRAINT `virtual_aliases_ibfk_1` FOREIGN KEY (`domain_id`) REFERENCES `virtual_domains` (`id`) ON DELETE CASCADE
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci');
  PREPARE st FROM @s; EXECUTE st; DEALLOCATE PREPARE st;
END //
DELIMITER ;

CALL make_schema('mailserver');
CALL make_schema('mailserver_test');
DROP PROCEDURE make_schema;

-- Dev data resembling production: one domain, one existing mailbox, one alias.
INSERT INTO mailserver.virtual_domains (id, name) VALUES (1, 'techomato.com');
INSERT INTO mailserver.virtual_users (domain_id, email, password)
  VALUES (1, 'koushik.mallik@techomato.com', '{SHA512-CRYPT}$6$devonly$notarealhash');
INSERT INTO mailserver.virtual_aliases (domain_id, source, destination)
  VALUES (1, 'hello@techomato.com', 'koushik.mallik@techomato.com');

-- Least-privilege account for the Techomato Email API (mirrors docs/PHASE2_SERVER_CHANGES.md).
CREATE USER 'email_provisioner'@'%' IDENTIFIED BY 'email-dev-provisioner';
GRANT SELECT ON mailserver.virtual_domains TO 'email_provisioner'@'%';
GRANT SELECT ON mailserver.virtual_aliases TO 'email_provisioner'@'%';
GRANT SELECT, INSERT, DELETE, UPDATE (password) ON mailserver.virtual_users TO 'email_provisioner'@'%';
GRANT SELECT ON mailserver_test.virtual_domains TO 'email_provisioner'@'%';
GRANT SELECT ON mailserver_test.virtual_aliases TO 'email_provisioner'@'%';
GRANT SELECT, INSERT, DELETE, UPDATE (password) ON mailserver_test.virtual_users TO 'email_provisioner'@'%';
-- Test-suite resets (TRUNCATE needs DROP) go through a separate test-only account.
CREATE USER 'email_test_admin'@'%' IDENTIFIED BY 'email-dev-test-admin';
GRANT ALL ON mailserver_test.* TO 'email_test_admin'@'%';
-- Read-only account the dev/test Dovecot authenticates with (production Dovecot has its own `mailuser`).
CREATE USER 'dovecot_dev'@'%' IDENTIFIED BY 'email-dev-dovecot';
GRANT SELECT ON mailserver.virtual_users TO 'dovecot_dev'@'%';
GRANT SELECT ON mailserver_test.virtual_users TO 'dovecot_dev'@'%';
