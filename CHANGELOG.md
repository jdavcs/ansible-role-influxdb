# Changelog

## Unreleased (1.0.0)

Changes since 0.1. The role is for InfluxDB 1.x.

### Upgrading from 0.1

Servers on `usegalaxy_org.stats` or `usegalaxy_eu.influxdb`: see
[MIGRATING.md](MIGRATING.md).

- `influxdb_admin_user` and `influxdb_admin_password` are required. The role
  logs in as this user; in 0.1 it logged in as the first entry of
  `influxdb_users`. Move that entry to the admin variables: the admin user
  must not be listed in `influxdb_users`.
- The role no longer installs the `influxdb` Python package with pip and no
  longer needs `community.general`: users, databases and grants are managed by
  a module in the role that uses only the standard library.
- The role fails if the installed InfluxDB is not InfluxData's 1.x package,
  1.8 or later. Distributions ship 1.6.7 under the same package name.
- The role configures the InfluxData package repository itself. 0.1 relied on
  `dj-wasabi.telegraf` to do it. Both can run on one host (tested with
  `dj-wasabi.telegraf` 0.15.0); see "Package repository" in the README. Set
  `influxdb_manage_repo: false` if something else manages the repository.
- Variables the role no longer uses fail the run, naming what to do instead:
  - `influxdb_https_enabled`, `influxdb_http_protocol`, `influxdb_ssl_certs`,
    `influxdb_ssl_certificate`, `influxdb_ssl_certificate_key`: InfluxDB's
    built-in TLS is no longer configured. InfluxDB serves plain HTTP; put a
    TLS reverse proxy in front for remote clients.
  - `influxdb_user`: the package's unit always runs the service as
    `influxdb`. Set `influxdb_var_dir` for a non-standard data directory; the
    role creates it owned by `influxdb`.
  - `influxdb_conf_dir`, `influxdb_service_name`: fixed at `/etc/influxdb`
    and `influxdb`, the package's unit and start script. The start script
    reads only `/etc/influxdb/influxdb.conf`.
- Changed defaults. On upgrade, the configuration changes and InfluxDB
  restarts:
  - Usage reporting to InfluxData is off (`influxdb_reporting_disabled: true`;
    0.1 always sent it).
  - The HTTP access log and the query log are off (`influxdb_http_log_enabled`,
    `influxdb_query_log_enabled`; 0.1 always logged both).
  - The write cache is 1g (`influxdb_cache_max_memory_size`, InfluxDB's
    default; 0.1 used 128m).
  - InfluxDB listens on `127.0.0.1:8086` (`influxdb_http_bind_address`; 0.1:
    `:8086`, all interfaces) with authentication on (`influxdb_auth_enabled`;
    0.1: off). For clients on other hosts, put a TLS reverse proxy in front,
    or set both explicitly.
  - `auth-enabled` follows `influxdb_auth_enabled` alone; 0.1 also required
    `influxdb_users` to be defined.
  - `hostname`, `join`, `wal-logging-enabled` and `[ifql]` are no longer
    written: they are not InfluxDB 1.x settings.
- systemd's start timeout for InfluxDB is 1h (see Added).
- Supported platforms: EL 9, Ubuntu 22.04 and 24.04, Debian 13 (the tested
  ones).

### Added

- Databases (`influxdb_databases`), with an optional retention and shard
  duration for each. The database's default retention policy is changed in
  place. Shortening a retention deletes data and is refused unless
  `influxdb_allow_retention_decrease` is set.
- Grants and the admin flag of each user are kept in line with
  `influxdb_users`; changed passwords are updated.
- `influxdb_admin_password_previous`, to change the admin password.
- `influxdb_users_exclusive`, to drop users not in `influxdb_users` (never the
  admin user).
- A systemd drop-in setting the service's start timeout
  (`influxdb_systemd_start_timeout`, default `1h`). The package's start
  script waits for the HTTP API, and systemd's default 90s kills a large
  database that is still opening its shards
  ([influxdata/influxdb#22803](https://github.com/influxdata/influxdb/issues/22803)).
  The timeout stays finite: the start script keeps waiting even if InfluxDB
  has exited.
- The config is checked with `influxd config` before it is written: a syntax
  error or an invalid value fails the run and leaves the running config alone.
- `influxdb_reporting_disabled`, `influxdb_http_log_enabled`,
  `influxdb_query_log_enabled`, `influxdb_cache_max_memory_size`.
- `influxdb_http_host`, the host the role reaches the API on. By default the
  bind address's host, or `localhost` if InfluxDB listens on all interfaces.
- Input checks before any change: grants on databases that do not exist and
  are not in `influxdb_databases`, line breaks in names and passwords, empty
  names, a `shard_duration` under 1h.
- Check mode and diff mode for users, databases and grants. A run that is
  refused changes nothing; a run that fails reports the changes it applied
  (and `changed` if there are any), also when InfluxDB, or a proxy in front of
  it, sends an unexpected response. A change whose response was lost (a
  timeout, a 5xx) is listed in `uncertain`; one that was never sent
  (connection refused) is not.
- Check mode shows a retention decrease, with a warning that a real run
  fails unless it is allowed.
- The role reaches the API directly: an `http_proxy` in the environment,
  which would see the credentials, is ignored.

### Fixed

- Boolean variables are read as booleans: `-e influxdb_auth_enabled=false`
  passes the string `"false"`, which counted as true.
- An empty `influxdb_admin_user` or `influxdb_admin_password` fails the first
  check instead of a later step.
- `influxdb_upgrade` restarts InfluxDB when the package changes: the package
  does not, so 0.1 left the old version running.
- The role restarts InfluxDB with tasks instead of handlers, so it no longer
  runs other roles' pending handlers (0.1 flushed all of them).
- Users are created on a fresh install with auth enabled.
- curl is installed on Debian and Ubuntu: the package's start script needs it,
  and without it the service start timed out.

### Development

- Molecule scenarios: `default`, `reconcile`, `noauth`, `telegraf`,
  `upgrade`, `distropkg`; unit tests for the module. See CONTRIBUTING.md.
