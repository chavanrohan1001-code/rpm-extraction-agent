-- Creates the synthetic database and restricted login used by the integration tests.
-- Run as an administrator, on a local development server only. Run it again after it changes:
--   sqlcmd -S localhost\SQLEXPRESS -E -C -b -i tests\sql\setup_test_db.sql
-- To remove everything:
--   DROP DATABASE RPM_Connector_Test; DROP LOGIN rpm_connector_test_reader;
SET NOCOUNT ON;
GO
IF DB_ID('RPM_Connector_Test') IS NULL CREATE DATABASE RPM_Connector_Test;
GO
IF NOT EXISTS (SELECT 1 FROM sys.change_tracking_databases
               WHERE database_id = DB_ID('RPM_Connector_Test'))
    ALTER DATABASE RPM_Connector_Test SET CHANGE_TRACKING = ON
        (CHANGE_RETENTION = 2 DAYS, AUTO_CLEANUP = ON);
GO
ALTER DATABASE RPM_Connector_Test SET ALLOW_SNAPSHOT_ISOLATION ON;
GO
-- Tests impersonate this login, so nobody needs its password: it is random and not shown.
IF SUSER_ID('rpm_connector_test_reader') IS NULL
BEGIN
    DECLARE @sql nvarchar(max) = N'CREATE LOGIN rpm_connector_test_reader WITH PASSWORD = '''
        + CONVERT(nvarchar(100), CRYPT_GEN_RANDOM(32), 2) + N'aZ!''';
    EXEC (@sql);
END;
GO
USE RPM_Connector_Test;
GO
IF OBJECT_ID('dbo.device') IS NULL
BEGIN
    CREATE TABLE dbo.device (
        device_id varchar(12) COLLATE SQL_Latin1_General_CP1_CI_AS NOT NULL PRIMARY KEY,
        device_status varchar(10) NOT NULL,
        row_ver rowversion);
    ALTER TABLE dbo.device ENABLE CHANGE_TRACKING;
END;
IF OBJECT_ID('dbo.reading') IS NULL
BEGIN
    -- Key order differs from column order on purpose.
    CREATE TABLE dbo.reading (
        reading_no int NOT NULL,
        site varchar(10) NOT NULL,
        note nvarchar(50) NULL,
        CONSTRAINT pk_reading PRIMARY KEY (site, reading_no));
    ALTER TABLE dbo.reading ENABLE CHANGE_TRACKING;
END;
IF COL_LENGTH('dbo.reading', 'isDeleted') IS NULL
    ALTER TABLE dbo.reading ADD isDeleted bit NOT NULL CONSTRAINT df_reading_deleted DEFAULT 0;
IF OBJECT_ID('dbo.untracked') IS NULL
    CREATE TABLE dbo.untracked (id int NOT NULL PRIMARY KEY);
IF USER_ID('rpm_connector_test_reader') IS NULL
    CREATE USER rpm_connector_test_reader FOR LOGIN rpm_connector_test_reader;
GRANT SELECT, VIEW CHANGE TRACKING ON SCHEMA::dbo TO rpm_connector_test_reader;
GO
