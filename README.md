# InfluxDB

Ansible role for installing and configuring InfluxDB 1.x (not 2.x or 3.x,
which have a different API and access model).

Migrating a server from `usegalaxy_org.stats` or `usegalaxy_eu.influxdb`:
see [MIGRATING.md](MIGRATING.md).

## Role Variables

| variable | default | notes |
|:---|:---|:---|
| influxdb_manage_repo | `true` ||
| influxdb_repo_key_url | InfluxData archive key ||
| influxdb_apt_repo_url | `https://repos.influxdata.com/debian` ||
| influxdb_yum_repo_baseurl | `https://repos.influxdata.com/stable/$basearch/main` ||
| influxdb_upgrade | `false` | upgrade the package to the latest 1.x, and restart InfluxDB |
| influxdb_backup_configs | `false` | keep a backup of `influxdb.conf` when it changes |
| influxdb_var_dir | `/var/lib/influxdb` | changing it does not move the data: see [MIGRATING.md](MIGRATING.md#changing-the-data-directory) |
| influxdb_reporting_disabled | `true` ||
| influxdb_http_log_enabled | `false` ||
| influxdb_query_log_enabled | `false` ||
| influxdb_cache_max_memory_size | `1g` ||
| influxdb_systemd_start_timeout | `1h` | how long systemd waits for a start |
| influxdb_auth_enabled | `true` ||
| influxdb_http_host | the bind address's host | host the role uses to reach the API; `localhost` if InfluxDB listens on all interfaces |
| influxdb_http_bind_address | `127.0.0.1:8086` ||
| influxdb_admin_user || required |
| influxdb_admin_password || required |
| influxdb_admin_password_previous || to change the admin password |
| influxdb_users | `[]` ||
| influxdb_users_exclusive | `false` ||
| influxdb_databases | `[]` ||
| influxdb_allow_retention_decrease | `false` | to shorten a retention |

InfluxDB serves plain HTTP: the role does not configure its built-in TLS.
By default it listens on `127.0.0.1:8086` with authentication on. For clients
on other hosts, put a TLS reverse proxy such as nginx in front of it. Setting
`influxdb_http_bind_address: ":8086"` accepts plain HTTP from any host.

## Package repository

The role configures the InfluxData repository (`influxdb_manage_repo`).
`dj-wasabi.telegraf` (0.15.0 or later) configures the same repository under
other names. Both use the key path
`/usr/share/keyrings/influxdata-archive.asc`, so apt accepts both:
`molecule/telegraf` runs the Telegraf role first, then this role, then both
again. apt refuses one repository URL with different key paths, so a
Telegraf role version that moves its key would break apt: rerun that
scenario when changing its version. 0.14.x fetches an expired key on EL.
To have a single owner instead, set `influxdb_manage_repo: false` and run the
Telegraf role first.

- The role needs InfluxData's InfluxDB 1.x package, 1.8 or later, and fails
  otherwise. Ubuntu and Debian ship InfluxDB 1.6.7 under the same package
  name: with `influxdb_manage_repo: false`, something else must provide the
  InfluxData repository or a mirror of it.
- The signing key is fetched on every run, to pick up key rotations, and
  written only if it is a PGP public key: an error page would break apt for
  every repository that uses the keyring.
- The package lists are refreshed when the repository changes, for
  `influxdb_upgrade`, or when they are over an hour old.

## Users, databases and grants

The role creates `influxdb_admin_user` (an admin) and every user in
`influxdb_users`, creates the databases in `influxdb_databases`, and keeps
passwords, the admin flag and grants in line with the variables. Users that
are not listed are left alone, unless `influxdb_users_exclusive` is true: then
they are dropped (except `influxdb_admin_user`). Run in check mode first
(`--check --diff`) to see which users would be dropped.

```yaml
influxdb_databases:
  - telegraf                # retention left alone
  - name: galaxy
    retention: 90d          # duration, or INF
    shard_duration: 1d      # optional; InfluxDB's default for the duration
influxdb_users:
  - user_name: telegraf
    user_password: "{{ vault_influxdb_telegraf_password }}"
    grants:
      - database: telegraf
        privilege: WRITE      # READ, WRITE or ALL
  - user_name: grafana
    user_password: "{{ vault_influxdb_grafana_password }}"
    grants:
      - database: telegraf
        privilege: READ
  - user_name: ops
    user_password: "{{ vault_influxdb_ops_password }}"
    admin: true
```

- With `retention`, the database's default retention policy (normally
  `autogen`) is kept at that duration, changed in place, so queries that name
  the policy keep working. Without it, retention is not touched.
  `shard_duration` is always set (to InfluxDB's default for the duration if
  not given): InfluxDB keeps the old shard duration when only the duration
  changes, and refuses a duration shorter than the shard duration.
- Shortening a retention (including from `INF`) makes InfluxDB delete the
  data older than the new duration within 30 minutes. The role refuses it,
  failing before it changes anything, unless
  `influxdb_allow_retention_decrease` is true: set it for one run, after
  checking the change with `--check --diff` (check mode lists the decrease
  and warns that a real run would fail). Lengthening a retention or
  changing only the shard duration deletes nothing.
- `grants` lists all of a user's privileges: any others are revoked, and an
  empty list revokes all of them. Without `grants`, a user's privileges are
  not touched. Grants are ignored for admin users.
- InfluxDB cannot show a password, only accept or reject it, so the role logs
  in as each user to check it. Passwords are updated only while
  `influxdb_auth_enabled` is true (with auth off, every password is accepted).
- To change the admin password, set the new `influxdb_admin_password` and,
  for one run, `influxdb_admin_password_previous` to the current one.
- User names cannot contain `:`, and each user may be listed only once (the
  admin user not at all).
- A grant's database must exist or be in `influxdb_databases`: the role
  checks this before it changes anything.
- Names and passwords cannot contain line breaks: a password read from a
  file with a trailing newline is refused, without showing it.
- `shard_duration` must be at least 1h (InfluxDB rounds a shorter one up).
- The work is done by the module in `library/influxdb_objects.py`, which needs
  nothing beyond Python on the target. It supports check mode and lists its
  changes (without passwords) in its output and with `--diff`. If it fails,
  `changes` lists what it applied; a change whose response was lost (a
  timeout, a 5xx) is listed in `uncertain`, as it may or may not have
  been applied. The role reaches the API directly, ignoring `http_proxy`. Rerunning is safe: the module reads the current state first.
  Check mode needs InfluxDB to be installed and running: on a new host, the
  role's first run cannot be checked. While InfluxDB has authentication on
  and no admin user yet (as when turning authentication on for an existing
  InfluxDB), nothing can be read: check mode lists every database and user as
  new, and says so.

## Example Playbook

```yaml
- hosts: monitoring
  roles:
    - role: galaxyproject.influxdb
      vars:
        influxdb_admin_user: admin
        influxdb_admin_password: "{{ vault_influxdb_admin_password }}"
```

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for running the tests.

## License

[MIT](LICENSE)
