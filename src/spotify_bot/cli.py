"""``bot`` command line entry point.

Commands are registered here up front; later tasks replace the stubs with
real implementations.
"""

import typer

app = typer.Typer(
    no_args_is_help=True,
    help="Spotify to Telegram channel bot.",
)


def _not_implemented() -> None:
    typer.echo("this command is not implemented yet", err=True)
    raise typer.Exit(code=1)


@app.command()
def run() -> None:
    """Start the scheduler, Telegram polling and the publish loop."""
    _not_implemented()


@app.command()
def auth() -> None:
    """Run the one-time Spotify PKCE authorization."""
    _not_implemented()


@app.command()
def poll() -> None:
    """Poll Spotify once and enqueue new tracks."""
    _not_implemented()


@app.command()
def scan() -> None:
    """Index audio files from the inbox."""
    _not_implemented()


@app.command()
def coverage() -> None:
    """Report Spotify library coverage."""
    _not_implemented()


@app.command()
def backfill() -> None:
    """Inspect or run the backfill queue."""
    _not_implemented()


@app.command()
def render() -> None:
    """Render card previews."""
    _not_implemented()


@app.command()
def publish() -> None:
    """Publish one queued track."""
    _not_implemented()


@app.command()
def doctor() -> None:
    """Check configuration, disk, permissions and Telegram access."""
    _not_implemented()


@app.command()
def backup() -> None:
    """Back up the SQLite database."""
    _not_implemented()


def main() -> None:
    """Console script entry point."""
    app()
