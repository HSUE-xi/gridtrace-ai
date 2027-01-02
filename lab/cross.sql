\getenv app_password APP_DB_PASSWORD
CREATE ROLE gt_app LOGIN PASSWORD :'app_password';
GRANT CONNECT ON DATABASE gridtrace TO gt_app;
CREATE SCHEMA gt_app AUTHORIZATION gt_app;
