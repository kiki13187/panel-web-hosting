import os

from .app import create_app, create_socketio


def main() -> None:
    app = create_app()
    socketio = create_socketio(app)

    port = int(os.getenv("PANEL_PORT", "8080"))
    host = os.getenv("PANEL_BIND", "0.0.0.0")
    socketio.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
