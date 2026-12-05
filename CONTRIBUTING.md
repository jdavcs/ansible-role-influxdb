# Contributing

Every change in behavior comes with a test that fails without it.

## Setup

Tests need Docker and Python 3. From the role directory:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install ansible-core ansible-lint molecule molecule-plugins[docker]
```

## Tests

```bash
ansible-lint                                   # lint
python -m unittest discover -s tests/unit      # unit tests of library/influxdb_objects.py
molecule test -s reconcile                     # one scenario
molecule test --all                            # every scenario
```

| scenario | platforms | covers |
|:---|:---|:---|
| `default` | Rocky 9, Ubuntu 22.04 and 24.04, Debian 13 | install, config, auth, users, grants, name quoting, no start timeout, idempotence, check mode |
| `reconcile` | Ubuntu 24.04 | changes on a second run: passwords (admin included), grants, admin flag, retention and its guard, exclusive users, failure messages, removed variables, invalid config refused |
| `noauth` | Ubuntu 24.04 | authentication disabled, non-default data directory, a finite start timeout |
| `upgrade` | Ubuntu 24.04 | a host that already runs an older InfluxDB with data: the role takes it over, then upgrades the package; the new version runs and the data survives |
| `telegraf` | Rocky 9, Ubuntu 24.04, Debian 13 | next to `dj-wasabi.telegraf`, which configures the same InfluxData repository: both repositories work, idempotence, check mode, Telegraf writes metrics with its own credentials |

`reconcile` and `noauth` test the HTTP API logic, which does not depend on
the OS, so they run on one platform. `telegraf` installs the Telegraf role and
the collections it needs inside the scenario, not in `~/.ansible`.

While working on a scenario, `molecule converge -s <name>` and
`molecule verify -s <name>` keep the containers between runs;
`molecule destroy -s <name>` removes them. If Molecule reports stale state,
run `molecule reset -s <name>`.

## Layout

- `library/influxdb_objects.py`: module that manages users, databases,
  grants and retention over the HTTP API (stdlib only on the target). Its
  decisions are in `plan()`, which the unit tests cover without a server.
- `tasks/objects.yml`: calls the module.
- Molecule playbooks that call the module directly find it through
  `ANSIBLE_LIBRARY` (set in their `molecule.yml`); `.ansible-lint` lists it
  in `mock_modules`.
