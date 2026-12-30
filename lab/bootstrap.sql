DO $$
BEGIN
    EXECUTE format('CREATE ROLE gt_app LOGIN PASSWORD %L', pg_read_file('/run/dbkeys/db'));
END
$$;
GRANT CONNECT ON DATABASE gridtrace TO gt_app;
CREATE SCHEMA gt_app AUTHORIZATION gt_app;
