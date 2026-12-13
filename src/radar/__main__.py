"""`python -m radar`: the same CLI as the `radar` command (used by `radar serve`)."""

from radar.cli import app

app(prog_name="radar")
