"""PyInstaller entry of MAE-Agent.exe (packaging/MAE-Agent.spec); the checkout root is on pathex."""

from app.adapters.inbound.desktop.desktop import main

if __name__ == "__main__":
    raise SystemExit(main())
