"""Exercise the stopped SQLite snapshot and replacement on the CI Docker daemon."""

import runpy
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVER = """
import http.server, json, pathlib
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        data = {'status': 'ok'} if self.path == '/api/health' else {'version': pathlib.Path('/app/VERSION').read_text().strip()}
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())
http.server.ThreadingHTTPServer(('127.0.0.1', 8080), Handler).serve_forever()
"""
COMMIT = """
import sqlite3
with sqlite3.connect('/data/db/tailbale.db') as database:
    database.execute("INSERT INTO entries VALUES ('last committed write')")
"""


def main() -> None:
    helper = runpy.run_path(str(ROOT / "update-tailbale.py"))
    before, after = "tailbale:ci", "tailbale:update-smoke-candidate"
    version = (ROOT / "VERSION").read_text().strip()
    with tempfile.TemporaryDirectory(prefix="tailbale-update-smoke-") as temporary:
        project = Path(temporary)
        data = project / "data"
        database = data / "db" / "tailbale.db"
        database.parent.mkdir(parents=True)
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("CREATE TABLE entries (message TEXT)")
        compose = helper["Compose"](project)
        compose.require_local_daemon()
        compose.config = {"name": project.name, "services": {"tailbale": {
            "image": before,
            "command": ["python", "-c", SERVER],
            "volumes": [{"type": "bind", "source": str(data), "target": "/data"}],
            "healthcheck": {"test": ["CMD", "python", "-c", helper["PROBE"]], "interval": "1s", "timeout": "2s"},
        }}}
        compose.run([*compose.docker, "tag", before, after], 15)
        try:
            compose.recreate(before)
            compose.wait_healthy(before, version, data)
            incumbent = compose.container()["Id"]
            compose.run([*compose.docker, "exec", incumbent, "python", "-c", COMMIT], 10)
            compose.stop_for_backup(before, data)
            backup = data / "backups" / "pre-update.db"
            helper["backup_database"](database, backup)
            compose.recreate(after)
            compose.wait_healthy(after, version, data)
            assert compose.container()["Id"] != incumbent
            with closing(sqlite3.connect(backup)) as connection:
                assert connection.execute("SELECT message FROM entries").fetchall() == [("last committed write",)]
        finally:
            compose.command(["down"], 30)


if __name__ == "__main__":
    main()
