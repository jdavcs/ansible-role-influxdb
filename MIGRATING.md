# Migrating to galaxyproject.influxdb

From the roles the Galaxy servers use: `usegalaxy_org.stats`
(usegalaxy.org, in `galaxyproject/infrastructure-playbook`) and
`usegalaxy_eu.influxdb` (usegalaxy.ca). The role takes over the installed
InfluxDB package and its data: nothing is reinstalled or moved.

## Before the first run

- Back up the data: `influxd backup -portable <dir>` (RPC on
  `127.0.0.1:8088`, which the role keeps).
- Time the first start. The package's start script runs
  `influx_inspect buildtsi -compact-series-file` over every shard before each
  start; a server started another way (as by `usegalaxy_org.stats`'s unit)
  has never run it. Run it on a copy of the data, and set
  `influxdb_systemd_start_timeout` above that time if it exceeds the default
  1h.
- List every database that a user's `grants` refer to in
  `influxdb_databases`: the role refuses grants on databases it does not
  know.
- Before setting `retention` on a database, check what it is:
  `SHOW RETENTION POLICIES ON <db>`. The role changes the default policy in
  place and refuses to shorten it unless `influxdb_allow_retention_decrease`
  is set.
- Remove variables of the old role from the inventory (see the tables
  below), then run with `--check --diff` and read the changes.

## Defaults that differ

On the first run the role rewrites `/etc/influxdb/influxdb.conf` and restarts
InfluxDB. Settings a migrating server is likely to notice:

| setting | this role | `usegalaxy_org.stats` | `usegalaxy_eu.influxdb` |
|:---|:---|:---|:---|
| HTTP bind address | `127.0.0.1:8086` | site sets `127.0.0.1:8086` | `:8086` |
| authentication | on | site sets on | off |
| HTTP access log | off | on | on |
| query log | off | on | on |
| usage reporting to InfluxData | off | on | on |
| write cache (`cache-max-memory-size`) | `1g` | `128m` | `1048576000` |
| `pprof-enabled` | false | false | true |
| `max-row-limit` | 0 (none) | 0 | 10000 |
| `[subscriber]` | off | off | on |

For remote writers (Telegraf on other hosts), keep InfluxDB on `127.0.0.1`
and put a TLS reverse proxy in front. To keep accepting plain HTTP from other
hosts instead, set `influxdb_http_bind_address: ":8086"`.

## From usegalaxy_org.stats

| `usegalaxy_org.stats` | `galaxyproject.influxdb` |
|:---|:---|
| `stats_influxdb_http_bind_address` | `influxdb_http_bind_address` |
| `stats_influxdb_auth_enabled` | `influxdb_auth_enabled` (default true) |
| `stats_influxdb_users[0]` (the login user) | `influxdb_admin_user`, `influxdb_admin_password` |
| `stats_influxdb_users[1:]` | `influxdb_users` (same `grants` shape) |
| - | `influxdb_databases`: list the existing databases |
| `stats_influxdb_var_dir` | `influxdb_var_dir` |
| `stats_influxdb_conf_dir` | none: fixed at `/etc/influxdb` |
| `stats_user` | none: the service runs as `influxdb` |
| `stats_upgrade` | `influxdb_upgrade` |
| `stats_backup_configs` | `influxdb_backup_configs` |
| `stats_influxdb_https_enabled`, `stats_influxdb_ssl_*` | none: TLS in a reverse proxy |

- The role uses the package's systemd unit, with a drop-in for the start
  timeout. Remove the custom unit the old role installed, before the first
  run:

  ```bash
  rm /etc/systemd/system/influxdb.service
  systemctl daemon-reload
  ```

- The old role ran `pip install influxdb` for `community.general`'s module;
  this role needs neither.

## From usegalaxy_eu.influxdb

| `usegalaxy_eu.influxdb` | `galaxyproject.influxdb` |
|:---|:---|
| `influxdb_http_bind_address` | same name |
| `influxdb_http_auth_enabled` | `influxdb_auth_enabled` (default true) |
| `influxdb_base_data_dir` | `influxdb_var_dir` |
| `influxdb_data_cache_max_memory_size` | `influxdb_cache_max_memory_size` |
| `influxdb_data_query_log_enabled` | `influxdb_query_log_enabled` |
| `influxdb_http_log_enabled` | same name (default false) |
| `influxdb_reporting_disabled` | same name (default true) |
| `influxdb_user`, `influxdb_config_dir` | none (the role refuses `influxdb_user`) |
| other `[section]` settings | not configurable: the role's template |

- The old role's `/etc/influxdb/influxdb.generated.conf` is no longer used
  and can be deleted.
- Turning authentication on breaks every client that writes or reads
  without credentials: Telegraf on every host and the Grafana datasource. In
  order:
  1. Run the role with `influxdb_auth_enabled: false` and the users for the
     clients in `influxdb_users`. With authentication off, the role creates
     the users and their grants (it cannot check the passwords of existing
     ones).
  2. Give each client its credentials.
  3. Run the role with authentication on (the default).
- On a server without an admin user and with authentication on, check mode
  cannot read anything: it lists every database and user as new, and says
  so.

## Telegraf

- `dj-wasabi.telegraf` configures the same InfluxData repository; the two
  roles share the key file. Use 0.15.0 or later: 0.14.x fetches the expired
  `influxdata-archive_compat.key` on EL (accepted on EL 9, refused on EL 10).
- With authentication on, give Telegraf's InfluxDB output a user with
  `WRITE` on its database, and set `skip_database_creation = true` (creating
  a database needs an admin): list the database in `influxdb_databases`
  instead.

## Changing the data directory

`influxdb_var_dir` only points InfluxDB elsewhere: the role does not move
data. Changing it on a running server starts InfluxDB on an empty directory,
and the role then creates the admin user and databases there, so the server
looks healthy. Stop InfluxDB and move `meta`, `data` and `wal` first. The
package's unit and start script keep their PID file in `/var/lib/influxdb`,
which must stay.
