# Start Orca with a working database

Install and start Docker Desktop, or use Docker Engine with the Compose plugin. The first build needs internet access to download images and dependencies. Bash, Python, Node.js and a separate PostgreSQL installation are unnecessary on the host.

Open a terminal in this source folder, which contains `compose.demo.yaml`, and run:

```sh
docker compose -f compose.demo.yaml up --build --wait
```

Open [Orca](http://localhost:8080). Go to **Leaderboard → Market Leaderboard**, search for **Harbor City**, open the result, and scroll to **12- and 24-hour market forecasts**. The synthetic market appears in the normal Orca Market Profile. Both forecasts carry forward the 68% YES quote. Switching to NO carries forward 32%. The UI labels the example as synthetic.

- [Database health](http://localhost:8080/health) should return `{"status":"ok","database":"ok"}`.
- [Market profile](http://localhost:8080/markets/orca-demo-harbor-shuttle) opens the sample directly.
- Compose starts PostgreSQL, waits for it to accept connections, applies the repository migrations and seeds the fixture before it starts the API. These steps run again safely on restart. The database listens only on the internal Compose network. Logs are available through `docker compose -f compose.demo.yaml logs`.
- If port 8080 is already occupied, set the environment variable `ORCA_DEMO_PORT` to a free local port before running Compose and use that port in the links above. For example, in PowerShell run `$env:ORCA_DEMO_PORT = "8082"`.
- Stop the services with `docker compose -f compose.demo.yaml down`. The local demo volume persists for the next start. Use your operating system’s file browser to locate the source folder if it was extracted from the submission ZIP.

The group recording uses a separately authorized archived database and real market. The bundled fixture exercises the same routes and forecast display using fictional rows. It is separate from the notebook and the research evidence. No database dump or Polymarket account is required.

[Fixture design and manual seed](dashboard-demo-fixture.md)
