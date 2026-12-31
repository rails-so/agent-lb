from __future__ import annotations

import uvicorn

from app.core.runtime_logging import install_crash_hooks, model_door_log_config
from app.modules.model_door.config import DoorConfig
from app.modules.model_door.door import build_app


def main() -> None:
    config = DoorConfig.from_env()
    install_crash_hooks()
    uvicorn.run(
        build_app(config),
        host=config.host,
        port=config.port,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        log_level="warning",
        log_config=model_door_log_config(),
    )


if __name__ == "__main__":
    main()
