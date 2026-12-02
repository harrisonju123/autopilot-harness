# Project memory

- Keep git, GitHub, toolchain probes and worktree-guard retries outside SQLite write transactions; revalidate ownership and task state inside short immediate transactions before applying changes.
- SQLite mode=ro can create or update WAL sidecars. When the source directory must remain unchanged, copy the database and WAL with plain file reads, verify their metadata stayed stable, and open only the copy.
- Supervisor.set_setting calls db.commit() directly, even inside tx(). Write settings with db.execute inside transactions and use _commit() to respect the outer transaction.
