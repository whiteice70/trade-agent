-- Local development / integration bootstrap for the v2 runtime role.
-- Production: run the equivalent from the secret manager; never commit real passwords.
--   ALTER ROLE trade_app LOGIN PASSWORD '<from secret>';
ALTER ROLE trade_app LOGIN PASSWORD 'trade_app_dev_password';
COMMENT ON ROLE trade_app IS 'TradeDesk runtime role: NOSUPERUSER NOBYPASSRLS, DML only, subject to RLS';
